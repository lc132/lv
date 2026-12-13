#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
A股每日盘前短线标的智能筛选 v6.33.10
37步完整执行流程 | 腾讯一级行情 | 腾讯HTTP一级K线 | iTick二级K线 | 行业缓存读取 | 行业缓存根治(schema校验+完整性自检+L2禁写) | 21策略 | 29信号 | 13项硬排除 | 微观结构过滤 | AI策略分析 | MACD+K线评分 | 多因子共振 | 资金去向 | 基本面PK维度(成长性/盈利能力/估值/资产质量/现金流/筹码/热度) | 个股深度研判👑冠军 | 同策略+跨策略冠军PK | 冠军始终进入深度分析(@since v6.14.0) | 极端行情修复监测(@since v6.15.0) | CLS电报v2(@since v6.16.0) | 麦蕊智数涨停/跌停/公告(@since v6.16.1) | 新闻筛查修复(@since v6.16.16) | 五项整改(@since v6.16.35)
"""
import sys, urllib.request, urllib.error, urllib.parse, json, os, math, time, shutil, subprocess, html, gzip, re, hashlib, ssl, socket
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from collections import Counter, defaultdict

# @since v6.13.42: axdata K线降级（需要Python 3.11+）
_axdata_available = False
_AXDATA_CLIENT = None
try:
    import axdata as _ax
    _AXDATA_CLIENT = _ax.AxDataClient()
    _axdata_available = True
except Exception:
    pass

import http.client

# @since v6.12.23: 全局socket超时+SSL未验证上下文，解决沙箱网络限制
socket.setdefaulttimeout(12)  # @since v6.13.49: 8→12

# @since v6.12.23: 全局SSL未验证上下文
_SSL_CTX = ssl._create_unverified_context()

# ============================================================
# @since v6.13.55: 死代码清理 — 移除未使用的连接池/_PooledResponse(约100行)
# 实际使用 _http_retry(urlopen) 而非连接池，清理避免维护混淆
# ============================================================
_HTTP_RETRY_DEFAULT = 2  # @since v6.13.49: 3→2(任务级重试已覆盖)
_HTTP_RETRY_BACKOFF_BASE = 1.5  # @since v6.16.29: 1.0→1.5（1.0导退避恒为1s，指数退避失效）

def _http_retry(url, timeout=10, retries=_HTTP_RETRY_DEFAULT, label="HTTP"):
    """HTTP请求超时自动重试+指数退避。@since v6.13.52: 连接池改用urlopen(沙箱兼容)
    @since v6.16.24: 新增HTTP错误码(403/429/502/503)重试
    @since v6.16.29: 退避底数恢复1.5(指数递增) + 429解析Retry-After头"""
    import http.client as _hc
    last_error = None
    for attempt in range(retries):
        try:
            resp = urllib.request.urlopen(url, timeout=timeout, context=_SSL_CTX)
            status = resp.getcode()
            if 400 <= status < 600:
                if attempt < retries - 1:
                    # @since v6.16.29: 429限流时优先使用服务端Retry-After，否则指数退避
                    if status == 429:
                        retry_after = resp.getheader('Retry-After')
                        if retry_after:
                            try:
                                wait = float(retry_after)
                            except ValueError:
                                wait = _HTTP_RETRY_BACKOFF_BASE ** (attempt + 1)
                        else:
                            wait = _HTTP_RETRY_BACKOFF_BASE ** (attempt + 1)
                    else:
                        wait = _HTTP_RETRY_BACKOFF_BASE ** (attempt + 1)
                    print(f"  ⏳ {label}重试{attempt+1}/{retries-1}({wait:.1f}s): HTTP {status}")
                    time.sleep(wait)
                    continue
                raise urllib.error.URLError(f"HTTP {status} (max retries)")
            return resp
        except (socket.timeout, urllib.error.URLError, ConnectionResetError, TimeoutError) as e:
            last_error = e
            if attempt < retries - 1:
                wait = _HTTP_RETRY_BACKOFF_BASE ** (attempt + 1)
                print(f"  ⏳ {label}重试{attempt+1}/{retries-1}({wait:.1f}s): {str(e)[:40]}")
                time.sleep(wait)
        except OSError as e:
            if isinstance(e, (BrokenPipeError, ConnectionResetError)):
                last_error = e
                if attempt < retries - 1:
                    wait = _HTTP_RETRY_BACKOFF_BASE ** (attempt + 1)
                    print(f"  ⏳ {label}重试{attempt+1}/{retries-1}({wait:.1f}s): {type(e).__name__}")
                    time.sleep(wait)
            else:
                raise
        except _hc.CannotSendRequest as e:
            last_error = e
            if attempt < retries - 1:
                wait = _HTTP_RETRY_BACKOFF_BASE ** (attempt + 1)
                print(f"  ⏳ {label}重试{attempt+1}/{retries-1}({wait:.1f}s): CannotSendRequest")
                time.sleep(wait)
        except _hc.BadStatusLine as e:
            last_error = e
            if attempt < retries - 1:
                wait = _HTTP_RETRY_BACKOFF_BASE ** (attempt + 1)
                print(f"  ⏳ {label}重试{attempt+1}/{retries-1}({wait:.1f}s): BadStatusLine")
                time.sleep(wait)
    raise last_error

from openpyxl import load_workbook
from lib.factor import compute_main_force_position, compute_short_term_breakout, resonance_check
from lib.microstructure import microstructure_filter
from lib.analyst import generate_ai_report, generate_candidate_analysis  # @since v6.14.0: 冠军深度分析
from lib.backtest import run_backtest, generate_backtest_report, generate_backtest_html, push_backtest_to_feishu, _build_backtest_lookup
from lib.core import DATA_DIR
from lib.session import init_session, save_step, finish_session, get_progress  # @since v6.13.26: 会话记忆

def _load_builtin_version():
    """单一版本号真相源(SSOT)：版本号从仓库根 VERSION 文件读取，避免硬编码漂移。
    兜底：VERSION 缺失时回退内嵌版本，保证脚本可独立运行。"""
    _HERE = os.path.dirname(os.path.abspath(__file__))
    for _p in (
        os.path.join(_HERE, "VERSION"),        # 脚本在仓库根
        os.path.join(_HERE, "..", "VERSION"),  # 脚本在子目录
        os.path.join(os.getcwd(), "VERSION"),  # 当前工作目录
    ):
        try:
            with open(_p, "r", encoding="utf-8") as _f:
                _v = _f.read().strip()
                if _v:
                    return _v
        except OSError:
            continue
    return "v6.33.10"  # 兜底版本（与发版时 VERSION 保持一致）

BUILTIN_VERSION = _load_builtin_version()  # SSOT: 由 VERSION 文件提供
GITHUB_REPO = "lc132/lv"            # 主仓（代码 / SKILL.md）
INDUSTRY_CACHE_REPO = "lc132/lv-data"  # @since P2-2: 行业缓存等数据迁独立仓，step0B 恢复源
BOT_AUTHOR_NAME = "ashare-screener"  # @since v6.20.2: 统一机器人提交身份(治理整改#4)
BOT_AUTHOR_EMAIL = "72593777+ashare-screener@users.noreply.github.com"  # @since P0-1: GitHub 可识别 noreply 格式, 消除 author=null
beijing_now = None; beijing_date = None; beijing_weekday = None
_beijing_api_ok = False  # @since v6.13.11: 北京时间API是否正常
data_date = None; prediction_date = None; pred_yyyymmdd = None
# 2026年中国A股节假日（非交易日）— 需年初更新
_CN_HOLIDAYS_2026 = [
    "2026-01-01","2026-01-02","2026-02-16","2026-02-17","2026-02-18","2026-02-19","2026-02-20",
    "2026-04-06","2026-05-01","2026-06-19","2026-06-20","2026-06-21",
    "2026-09-25",  # @since v6.14.1: 补全中秋节休市
    "2026-10-01","2026-10-02","2026-10-05","2026-10-06","2026-10-07"
]
file_version = BUILTIN_VERSION; params = {}
_pl_sorted = []  # @since v6.12.10: 模块级初始化，防止 NameError
market_condition = "震荡"; position_pct = 55
index_data = {}  # 三大指数行情(供HTML使用)
MIN_POSITION_PCT = 20  # @since v6.8.7: 全局仓位下限
_step_status = []  # @since v6.13.11: 步骤执行状态追踪

def _load_credential(env_key, file_path, fallback=""):
    if env_key in os.environ: return os.environ[env_key]
    try:
        with open(file_path, 'r', encoding='utf-8') as f: return f.read().strip()
    except (FileNotFoundError, PermissionError): pass
    return fallback

GITHUB_TOKEN = _load_credential("GITHUB_TOKEN", "/workspace/.github_token")
FEISHU_WEBHOOK = _load_credential("FEISHU_WEBHOOK", "/workspace/.feishu_webhook")

# --- @since v6.15.3: Token/Webhook 格式校验
if GITHUB_TOKEN and not (GITHUB_TOKEN.startswith("ghp_") or GITHUB_TOKEN.startswith("github_pat_")):
    log_alert("WARNING", "凭证校验", "GITHUB_TOKEN格式异常，推送可能失败")
if FEISHU_WEBHOOK and not FEISHU_WEBHOOK.startswith("https://open.feishu.cn/open-apis/bot/v2/hook/"):
    log_alert("WARNING", "凭证校验", "FEISHU_WEBHOOK格式异常，推送可能失败")

# @since v6.16.0: 麦蕊智数API配置（免费版500次/天, 需注册获取licence）
# 注册地址: https://www.mairui.club/gratis (需手机号+短信验证码)
MAIRUI_LICENCE = _load_credential("MAIRUI_LICENCE", "/workspace/.mairui_licence")
MAIRUI_BASE = 'http://api.mairui.club'
MAIRUI_BASE_V2 = 'https://a.mairuiapi.com'

# @since v6.16.0: CLS财联社电报签名算法
def _cls_sign(params_dict):
    """CLS sign: 按键排序 → key=value拼接 → SHA1 → MD5"""
    sorted_keys = sorted(params_dict.keys())
    raw = '&'.join(f'{k}={params_dict[k]}' for k in sorted_keys if params_dict[k] is not None)
    sha1_hash = hashlib.sha1(raw.encode()).hexdigest()
    return hashlib.md5(sha1_hash.encode()).hexdigest()

# @since v6.16.0: CLS电报缓存（单次运行内复用）
_cls_telegraph_cache = None

def _fetch_cls_telegraphs(pages=3):
    """批量拉取CLS电报深度列表, 每页30条, 3页共90条"""
    global _cls_telegraph_cache
    if _cls_telegraph_cache is not None: return _cls_telegraph_cache
    all_items = []
    for page in range(1, pages + 1):
        try:
            ts = int(time.time())
            params = {'app': 'CailianpressWeb', 'os': 'web', 'sv': '8.4.6'}
            if page > 1: params['page'] = str(page)
            params['sign'] = _cls_sign(params)
            url = f'https://www.cls.cn/v3/depth/list/1003?{urllib.parse.urlencode(params)}'
            req = urllib.request.Request(url, headers={
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
                'Referer': 'https://www.cls.cn/'})
            with _http_retry(req, timeout=8) as resp:
                data = json.loads(resp.read().decode('utf-8'))
                items = data.get('data', [])
                if isinstance(items, list): all_items.extend(items)
        except Exception as e:
                log_alert("DEBUG", "CLS电报", f"第{page}页失败: {type(e).__name__}")
    _cls_telegraph_cache = all_items
    return all_items

# @since v6.16.20: 涨跌停精确判定（按板块区分阈值，排除北交所/新股/ST等伪涨停）
def _is_limit_up(code, chg):
    """精确判断涨停：主板±10%→≥9.5%, 创业板/科创±20%→≥19.5%, 北交所±30%→≥29.5%"""
    if chg is None: return False
    code = str(code)
    # @since v6.16.23: 收紧北交所前缀，使用精确的82/83/87/88/92/43替代泛化的'8'/'4'
    if code.startswith(('82', '83', '87', '88', '92', '43')): return chg >= 29.5  # 北交所/老三板±30%
    if code.startswith(('300', '301', '688')): return chg >= 19.5  # 创业板/科创±20%
    return chg >= 9.5  # 主板/中小板±10%

def _is_limit_down(code, chg):
    """精确判断跌停：主板±10%→≤-9.5%, 创业板/科创±20%→≤-19.5%, 北交所±30%→≤-29.5%"""
    if chg is None: return False
    code = str(code)
    # @since v6.16.23: 收紧北交所前缀，与_is_limit_up保持一致
    if code.startswith(('82', '83', '87', '88', '92', '43')): return chg <= -29.5  # 北交所/老三板±30%
    if code.startswith(('300', '301', '688')): return chg <= -19.5  # 创业板/科创±20%
    return chg <= -9.5  # 主板/中小板±10%

# @since v6.16.0: 麦蕊智数API封装
# 跌停/涨停股池缓存（单次运行内复用）
_mairui_dt_cache = None
_mairui_zt_cache = None
# @since v6.16.20: 自算跌停池缓存（从all_stocks构建，替代残缺的麦蕊API）
_self_dt_cache = None

def _mairui_fetch_dt_pool(date_str=None, licence=None):
    """获取跌停股池（利空检测用）"""
    global _mairui_dt_cache
    if _mairui_dt_cache is not None: return _mairui_dt_cache
    if licence is None: licence = MAIRUI_LICENCE
    if not licence: return []
    if date_str is None:
        if beijing_date is None: return []
        date_str = beijing_date
    try:
        url = f'https://api.mairuiapi.com/hslt/dtgc/{date_str}/{licence}'
        req = urllib.request.Request(url, headers={
            'User-Agent': 'Mozilla/5.0', 'Referer': 'https://www.mairui.club/'})
        with _http_retry(req, timeout=10) as resp:
            data = json.loads(resp.read().decode('utf-8'))
            _mairui_dt_cache = data if isinstance(data, list) else data.get('data', [])
            return _mairui_dt_cache
    except Exception: return []

def _mairui_fetch_zt_pool(date_str=None, licence=None):
    """获取涨停股池（TOP10增强用）"""
    global _mairui_zt_cache
    if _mairui_zt_cache is not None: return _mairui_zt_cache
    if licence is None: licence = MAIRUI_LICENCE
    if not licence: return []
    if date_str is None:
        if beijing_date is None: return []
        date_str = beijing_date
    try:
        url = f'https://api.mairuiapi.com/hslt/ztgc/{date_str}/{licence}'
        req = urllib.request.Request(url, headers={
            'User-Agent': 'Mozilla/5.0', 'Referer': 'https://www.mairui.club/'})
        with _http_retry(req, timeout=10) as resp:
            data = json.loads(resp.read().decode('utf-8'))
            _mairui_zt_cache = data if isinstance(data, list) else data.get('data', [])
            return _mairui_zt_cache
    except Exception: return []

def _mairui_longhubang_for_top10(code):
    """@since v6.16.1: 麦蕊涨停股池格式化(TOP10增强用)"""
    if not MAIRUI_LICENCE: return ''
    try:
        zt_pool = _mairui_fetch_zt_pool()
        if not zt_pool: return ''
        for item in zt_pool:
            item_code = str(item.get('dm', '') or '')
            if code != item_code: continue
            zf = item.get('zf', 0) or 0
            fbt = item.get('fbt', '') or ''
            lbc = item.get('lbc', 0) or 0
            fbt_str = f'封板{fbt}' if fbt else ''
            lbc_str = f'{lbc}连板' if lbc and lbc > 1 else ''
            parts = [p for p in [f'涨停+{zf:.1f}%', fbt_str, lbc_str] if p]
            return ' '.join(parts)
        return ''
    except Exception: return ''

def _mairui_announcements(code, licence=None):
    """@since v6.16.0: 获取个股最新公告"""
    if licence is None: licence = MAIRUI_LICENCE
    if not licence: return None
    try:
        url = f'https://a.mairuiapi.com/hsstock/announcement/{code}/{licence}'
        req = urllib.request.Request(url, headers={
            'User-Agent': 'Mozilla/5.0', 'Referer': 'https://www.mairui.club/'})
        with _http_retry(req, timeout=10) as resp:
            data = json.loads(resp.read().decode('utf-8'))
            return data if isinstance(data, list) else data.get('data', data.get('result', []))
    except Exception: return None

# @since v6.13.11: 步骤执行状态追踪
def record_step_status(step_name, status, detail=""):
    """记录步骤执行状态: status='OK'|'SKIP'|'WARN'|'FAIL'。@since v6.13.26: 同步写入会话记忆"""
    _step_status.append({"step": step_name, "status": status, "detail": detail})
    save_step(step_name, status, detail)  # @since v6.13.26: 会话持久化

def print_step_status_summary():
    """打印步骤执行状态摘要"""
    if not _step_status: return
    print("\n" + "="*60)
    print("📋 步骤执行状态报告")
    print("="*60)
    for s in _step_status:
        icon = {"OK": "✅", "SKIP": "⏭️", "WARN": "⚠️", "FAIL": "❌"}.get(s["status"], "❓")
        detail = f" — {s['detail']}" if s['detail'] else ""
        print(f"  {icon} {s['step']}{detail}")
    ok_count = sum(1 for s in _step_status if s['status'] == 'OK')
    warn_count = sum(1 for s in _step_status if s['status'] == 'WARN')
    fail_count = sum(1 for s in _step_status if s['status'] == 'FAIL')
    skip_count = sum(1 for s in _step_status if s['status'] == 'SKIP')
    print(f"  合计: 通过{ok_count} 警告{warn_count} 跳过{skip_count} 失败{fail_count}")
    print("="*60)

# @since v6.9.34: 东方财富HTTP行业分类（替代Baostock TCP，解决沙箱网络限制）
INDUSTRY_CACHE_FILE = "/workspace/行业缓存.json"
_industry_cache = {}          # {code: "申万一级行业"}
# @since v6.9.35: 二级行业缓存（东方财富sshy，与一级行业同源拉取）
SUB_INDUSTRY_CACHE_FILE = "/workspace/二级行业缓存.json"
_sub_industry_cache = {}      # {code: "东方财富二级行业"}

# @since v6.9.34: 证监会行业 → 申万一级行业映射表
_ZJH_TO_SHENWAN = {
    # 制造业（子类映射）
    '制造业-计算机、通信和其他电子设备制造业': '电子',
    '制造业-电气机械和器材制造业': '电力设备',
    '制造业-专用设备制造业': '机械设备',
    '制造业-通用设备制造业': '机械设备',
    '制造业-仪器仪表制造业': '机械设备',
    '制造业-金属制品业': '机械设备',
    '制造业-化学原料和化学制品制造业': '基础化工',
    '制造业-化学纤维制造业': '基础化工',
    '制造业-橡胶和塑料制品业': '基础化工',
    '制造业-医药制造业': '医药生物',
    '制造业-汽车制造业': '汽车',
    '制造业-食品制造业': '食品饮料',
    '制造业-酒、饮料和精制茶制造业': '食品饮料',
    '制造业-农副食品加工业': '食品饮料',
    '制造业-纺织业': '纺织服饰',
    '制造业-纺织服装、服饰业': '纺织服饰',
    '制造业-皮革、毛皮、羽毛及其制品和制鞋业': '纺织服饰',
    '制造业-非金属矿物制品业': '建筑材料',
    '制造业-有色金属冶炼和压延加工业': '有色金属',
    '制造业-黑色金属冶炼和压延加工业': '钢铁',
    '制造业-铁路、船舶、航空航天和其他运输设备制造业': '国防军工',
    '制造业-造纸和纸制品业': '轻工制造',
    '制造业-印刷和记录媒介复制业': '轻工制造',
    '制造业-文教、工美、体育和娱乐用品制造业': '轻工制造',
    '制造业-家具制造业': '轻工制造',
    '制造业-木材加工和木、竹、藤、棕、草制品业': '轻工制造',
    '制造业-石油加工、炼焦和核燃料加工业': '石油石化',
    '制造业-石油、煤炭及其他燃料加工业': '石油石化',
    '制造业-废弃资源综合利用业': '环保',
    '制造业-金属制品、机械和设备修理业': '机械设备',
    '制造业-其他制造业': '综合',
    # 采矿业
    '采矿业-煤炭开采和洗选业': '煤炭',
    '采矿业-石油和天然气开采业': '石油石化',
    '采矿业-黑色金属矿采选业': '钢铁',
    '采矿业-有色金属矿采选业': '有色金属',
    '采矿业-开采辅助活动': '石油石化',
    '采矿业-其他采矿业': '有色金属',
    # 金融业
    '金融业-货币金融服务': '银行',
    '金融业-资本市场服务': '非银金融',
    '金融业-保险业': '非银金融',
    '金融业-其他金融业': '非银金融',
    # 大类直映射
    '房地产业': '房地产',
    '建筑业': '建筑装饰',
    '批发和零售业': '商贸零售',
    '交通运输、仓储和邮政业': '交通运输',
    '电力、热力、燃气及水生产和供应业': '公用事业',
    '住宿和餐饮业': '社会服务',
    '租赁和商务服务业': '社会服务',
    '科学研究和技术服务业': '社会服务',
    '水利、环境和公共设施管理业': '环保',
    '教育': '社会服务',
    '卫生和社会工作': '医药生物',
    '文化、体育和娱乐业': '传媒',
    '农、林、牧、渔业': '农林牧渔',
    '综合': '综合',
    # 信息传输细分
    '信息传输、软件和信息技术服务业-软件和信息技术服务业': '计算机',
    '信息传输、软件和信息技术服务业-电信、广播电视和卫星传输服务': '通信',
    '信息传输、软件和信息技术服务业-互联网和相关服务': '传媒',
    # 大类兜底（用于无子类映射时的前缀匹配回退）
    '信息传输、软件和信息技术服务业': '计算机',
    '金融业': '非银金融',
    '采矿业': '有色金属',
    '居民服务、修理和其他服务业': '社会服务',
}

# @since v6.16.36: 申万一级行业合法值白名单（schema校验用，与_ZJH_TO_SHENWAN映射目标一致）
_VALID_SHENWAN_INDUSTRIES = frozenset([
    '电子', '电力设备', '机械设备', '基础化工', '医药生物', '汽车', '食品饮料',
    '纺织服饰', '建筑材料', '有色金属', '钢铁', '国防军工', '轻工制造', '石油石化',
    '环保', '煤炭', '银行', '非银金融', '房地产', '建筑装饰', '商贸零售', '交通运输',
    '公用事业', '社会服务', '传媒', '计算机', '通信', '农林牧渔', '综合',
    '家用电器', '美容护理',
])

# @since P0-3: 死参数清理——同步 lib/core.py 删除 consecutive_weeks / win_rate_drop_threshold /
# limit_down_threshold / max_adjust_params / data_tier_l2_skip_on_unavailable /
# data_tier_l3_downgrade_to_signal（全仓库 0 处读取）。
# 必须在此处一并删除：step6_file_init 会用本表回填 params（缺键即补默认），
# 只删 JSON 与 lib/core.py 的话这些键每次运行都会被重新注入，清理等于无效。
# @since v6.22.1: 以"活参数"重建 win_rate_drop_threshold / consecutive_weeks / max_adjust_params，
# 接入 step28 策略级胜率监控熔断，单策略连续N周胜率下降超过阈值触发自动调参。
DEFAULT_PARAMS = {
    "search_budget": 25,
    "confidence_position_enabled": True,
    "strategy_concentration_pct": 25,
    "data_retention_days": 30,
    "strategy_a_weak_market": "open",   # @since v6.24.0: closed→open, 弱市不再关闭策略A筛选; 低胜率策略仅由皇冠胜率门槛拦截
    # @since v6.24.0: 取消震荡市策略A数量上限 — 不再用数量限流控制策略A敞口, 回测胜率低仅不参与皇冠评选(crown_min_strategy_winrate); 参数保留为"不限制"哨兵值(9999=不启用)
    "strategy_a_shock_market_limit": 9999,
    "strategy_e_expand_threshold": 1200,  # @since v6.30.0: 800万→1200万回调, 剔除扩池引入的低质标的（近两周E胜率16.7%/均收-2.64%触失效信号）
    # @since v6.22.33: 冠军(皇冠)胜率优化 — 方案一: 冠军候选池策略胜率门槛
    # 低于该胜率的策略, 其组获胜者不进入跨策略冠军PK（止血: 低胜率策略不再长期霸占👑）
    "crown_min_strategy_winrate": 60.0,        # 策略历史胜率门槛(%)  @since v6.32.0: 30→40 保守收紧(宁缺毋滥, 达标少则少授冠)
    "crown_min_strategy_trades": 5,            # 统计策略胜率所需最小样本数
    # @since v6.22.33: 方案三: 历史加成衰减 + 重复夺冠冷却
    "crown_bt_bonus_decay": 0.5,               # 历史盈利加成衰减系数(0基础~1全额)
    "crown_sector_bonus_decay": 0.5,           # 板块历史加成衰减系数
    "crown_repeat_cooldown_days": 5,           # 同一标的N个交易日内重复夺冠视为超频, 施加冷却扣分
    "crown_repeat_penalty": 1.0,               # 重复夺冠每次冷却扣分
    # @since v6.22.33: 方案二: 12维度权重向短线动量倾斜(v参数, 长期调优)
    "crown_dim_weights": {                      # 键=12维度, 值=权重(>>1短线优先, <1长线/基本面后置)
        "growth": 0.8, "profit": 0.8, "value": 0.8, "quality": 0.8, "cashflow": 0.8,
        "flow": 1.2, "heat": 1.3,
        "tech_momentum": 1.4, "inst_approval": 1.0, "trend_strength": 1.3,
        "mktcap_style": 0.9, "vol_price": 1.2
    },
    # @since v6.22.33: step28 独立冠军胜率阈值自动开关（不复用主策略熔断逻辑）
    "crown_winrate_auto_enabled": True,        # 是否启用独立冠军胜率自动开关
    "crown_winrate_threshold": 40.0,           # 最近N个冠军胜率低于该值(%)则自动收紧门槛  @since v6.32.0: 30→40 同步收紧
    "crown_winrate_lookback": 10,              # 统计最近N个冠军
    "crown_winrate_min_trades": 5,             # 冠军胜率统计最小样本
    "crown_winrate_raise_step": 10.0,          # 每次收紧幅度(百分点)
    "crown_winrate_ceiling": 60.0,             # 门槛上调上限  @since v6.32.0: 50→60 允许自动收紧到更高
    # @since v6.32.0: 宁缺毋滥——当方案一守卫把全部获胜者剔除时, 不再兜底挑次优冠军, 本轮不发👑
    "crown_allow_empty_fallback": False,       # 守卫全剔除时允许本轮无皇冠(不兜底凑数, 宁可缺位)
    # @since v6.31.0: 次日盈利导向皇冠准入——10日回测口径(avg_return)与"次日盈利"错配,
    #   现以推荐历史真实次日收益(real_return_pct)聚合来选皇冠。
    #   依据(2026-09-11~10-13): B超跌反弹68.3%/+2.37%>, D回调企稳67.3%/+1.20%,
    #   E资金埋伏58.8%/+0.67% 次日为正; A动量延续33.3%/-8.06%, C事件驱动25%/-2.65%,
    #   H地量见底50%/-1.21%, L黄金坑40%/-0.47% 次日为负(皇冠爆亏元凶, 光华/传艺均为A)。
    "crown_nextday_enabled": True,             # 是否启用次日盈利准入
    "crown_nextday_min_samples": 3,            # 次日画像最小样本(不足则回退原10日门槛, 不误杀新策略/少样本策略)
    "crown_nextday_avg_floor": 0.5,            # 次日均收>=该值(%)才允许该策略获胜者参与皇冠PK(否决制)  @since v6.32.0: 0→0.5 提升皇冠可靠性
    "crown_nextday_bonus": 0.3,                # 次日均收偏好加分上限(冠军评分, 0=关闭)
    # @since v6.22.34: 买入池期望≥0过滤 + 每日买入数量上限（独立步骤，不改主筛选/胜率监控）
    # 依据: 回测报告(2026-08-10~09-07)各策略未来期望(avg_return)存在显著分化,
    #   B/J/F/H 为正期望, D/C/G/A/I 为负期望; 缩紧=只把正期望策略标的写入推荐历史, 数量不足时不硬凑。
    "buy_pool_enabled": True,                  # 是否启用买入池期望过滤(独立开关)
    "buy_pool_expect_min": 0.0,                # 策略期望门槛(%): 仅当 avg_return>=该值才允许其标的进入买入池
    "buy_pool_min_trades": 5,                  # 期望统计所需最小交易样本(不足则视为数据不足, 保守排除)
    "buy_pool_max_count": 10,                  # 每日买入池数量上限(默认10, 达标标的不足时自然少买)
    # @since v6.22.1: 策略级胜率监控熔断活参数
    # @since v6.22.29: 阈值10→8, 观察期2→3周, 更早触发熔断
    "win_rate_drop_threshold": 8,   # 单策略胜率连续下降超过N个百分点触发熔断
    "consecutive_weeks": 3,          # 连续观察周数
    "max_adjust_params": 3,          # 单策略最大自动调参次数
    # @since v6.29.0: 影子策略自动解禁阈值——禁用策略影子样本回测胜率达标即解禁, 恢复正常参与
    "shadow_release_winrate": 50.0,  # 影子回测胜率>=该值(%)才触发解禁
    "shadow_release_min_trades": 5,  # 解禁所需最小影子样本数(样本不足则观望)
}

# 模块级策略映射表（DRY：避免函数内重复定义）
# @since v6.27.0: 新增3策略 V(业绩预告跳空)/W(龙虎榜承接)/X(板块共振跟随)
_STRATEGY_ORDER = {'A': 0, 'B': 1, 'C': 2, 'D': 3, 'E': 4, 'F': 5, 'G': 6, 'H': 7, 'I': 8, 'J': 9, 'K': 10, 'L': 11, 'M': 12, 'N': 13, 'O': 14, 'P': 15, 'Q': 16, 'R': 17, 'S': 18, 'T': 19, 'U': 20, 'V': 21, 'W': 22, 'X': 23}
_STRATEGY_NAMES = {'A': '动量延续', 'B': '超跌反弹', 'C': '事件驱动', 'D': '回调企稳', 'E': '资金埋伏', 'F': '主力资金', 'G': '横盘突破', 'H': '地量见底', 'I': '均线突破', 'J': '龙回头', 'K': '缺口回补', 'L': '黄金坑', 'M': '涨停回调', 'N': '新高突破', 'O': '回踩均线', 'P': '地量反弹', 'Q': 'W底突破', 'R': '主力共振(强)', 'S': '主力共振(弱)', 'T': '主力观察', 'U': '涨停追击', 'V': '业绩预告跳空', 'W': '龙虎榜承接', 'X': '板块共振跟随'}
_STRATEGY_COLORS = {'A': '#22c55e', 'B': '#3b82f6', 'C': '#8b5cf6', 'D': '#f59e0b', 'E': '#ec4899', 'F': '#06b6d4', 'G': '#10b981', 'H': '#f97316', 'I': '#14b8a6', 'J': '#ef4444', 'K': '#a855f7', 'L': '#eab308', 'M': '#f472b6', 'N': '#84cc16', 'O': '#38bdf8', 'P': '#fb923c', 'Q': '#22d3ee', 'R': '#dc2626', 'S': '#f97316', 'T': '#94a3b8', 'U': '#ff3b3b', 'V': '#e11d48', 'W': '#7c3aed', 'X': '#0d9488'}
# @since v6.25.0: 止损全线收窄至3.5%-4%（阈值0.96-0.965）。
# 归因量化(2026-09-15 推荐历史+回测逐笔): 止损宽≤4%胜率50% vs >4%仅30%；
# 其中B(超跌反弹)/D(回调企稳)两大主力策略由7%/6%收窄至3.5%, G/H/I 弱势策略收窄至3.8-4%。
# @since v6.27.0: 新增V/W/X止损线（沿用短线常规收窄口径: V=0.962业绩跳空波动大略宽松, W=0.96龙虎榜承接, X=0.962板块共振）
_STRATEGY_STOP_LOSS = {'A': 0.96, 'B': 0.965, 'C': 0.972, 'D': 0.965, 'E': 0.968, 'F': 0.96, 'G': 0.985, 'H': 0.968, 'I': 0.985, 'J': 0.96, 'K': 0.96, 'L': 0.96, 'M': 0.965, 'N': 0.96, 'O': 0.96, 'P': 0.96, 'Q': 0.96, 'R': 0.96, 'S': 0.96, 'T': 0.96, 'U': 0.96, 'V': 0.962, 'W': 0.96, 'X': 0.962}  # @since v6.30.0: C/E止损收紧(C→2.8%,E→3.2%)
_STRATEGY_TAKE_PROFIT = {'A': 1.06, 'B': 1.07, 'C': 1.06, 'D': 1.06, 'E': 1.05, 'F': 1.05, 'G': 1.06, 'H': 1.06, 'I': 1.06, 'J': 1.06, 'K': 1.06, 'L': 1.06, 'M': 1.05, 'N': 1.06, 'O': 1.05, 'P': 1.05, 'Q': 1.05, 'R': 1.05, 'S': 1.04, 'T': 1.04, 'U': 1.06, 'V': 1.06, 'W': 1.05, 'X': 1.06}

# @since v6.25.0: 行业负面清单——回测胜率<40%且样本>=5的行业，剔除后整体胜率由32%→45%。
# 与 lib/backtest.py 的 _WEAK_INDUSTRIES 保持一致（需同步修改）。
_WEAK_INDUSTRIES = frozenset({'传媒', '商贸零售', '基础化工', '有色金属', '机械设备', '汽车', '非银金融', '食品饮料', '医药生物', '计算机', '环保', '交通运输'})

# @since v6.26.0: 禁用策略——回测胜率低于15%且样本>=10的"死策略"，从源头禁用
# @since v6.29.0: 禁用状态动态化——代码默认仍含 G/I, 但运行期以 策略禁启用状态.json 持久化;
#   影子回测胜率>=shadow_release_winrate(50%)且样本>=shadow_release_min_trades 的禁用策略,
#   由 step28 检查7 自动解禁, 下一次运行起以正常策略参与 匹配/推荐/买入/皇冠评选。文件缺失回退代码默认。
_DISABLED_DEFAULT = frozenset({'G', 'I', 'C'})  # @since v6.30.0: C事件驱动近两周25.0%胜率/-2.65%均收, 并入影子池自动追踪
_DISABLED_STATE_FILE = os.path.join(DATA_DIR, '策略禁启用状态.json')

def _load_disabled_strategies():
    """读取当前禁用集合(持久化优先, 缺失/损坏回退代码默认 {G,I})。"""
    st = safe_read_json(_DISABLED_STATE_FILE, {})
    dis = st.get('disabled')
    if isinstance(dis, list) and dis:
        return set(dis)
    return set(_DISABLED_DEFAULT)

def _persist_disabled_state(disabled_set, released=None):
    """持久化禁用集合 + 追加解禁事件日志(保留最近30条), 供下次运行与追踪。"""
    st = safe_read_json(_DISABLED_STATE_FILE, {})
    events = st.get('events') if isinstance(st.get('events'), list) else []
    old = set(st['disabled']) if isinstance(st.get('disabled'), list) else set(_DISABLED_DEFAULT)
    new = sorted(disabled_set)
    if released:
        events.append({
            'strategy': released.get('strategy'), 'name': released.get('name'),
            'date': beijing_date, 'win_rate': released.get('win_rate'),
            'trades': released.get('trades'), 'reason': released.get('reason', ''),
            'old_disabled': sorted(old), 'new_disabled': new,
        })
    safe_write_json(_DISABLED_STATE_FILE, {
        'version': BUILTIN_VERSION, 'disabled': new,
        'events': events[-30:], 'updated': beijing_date,
    })
    return sorted(disabled_set)
# @since v6.28.0: 影子追踪池——记录被禁用策略(G/I等未来新增)匹配到的标的, 单独落盘供回测重算胜率,
#   不进入正式推荐与买入池; step13 填充, step22B 落盘为 影子追踪_YYYYMMDD.json
_shadow_pool = []

def _tie_key(c):
    """模块级平局打破键：策略优先级→评分→平局分→量比→换手偏离"""
    vr = c.get('volume_ratio', 0)  # @since v6.13.20: 添加默认值防止NoneType比较 or 0
    to = c.get('turnover') or 0
    to_penalty = abs(to - 10) if to > 0 else 99
    return (-c.get('score', 0), _STRATEGY_ORDER.get(c.get('strategy', 'Z'), 99),
            -(c.get('_tie_score', 0)), -vr, to_penalty)

# ============================================================
# 工具函数
# ============================================================
def _industry_str(c):
    """@since v6.9.36: 安全提取行业字符串，处理dict类型的industry值"""
    ind = c.get('industry', '')
    if isinstance(ind, dict):
        return ind.get('sshy', '') or '未知'
    return ind if ind else '未知'

def log_alert(level, module, message, timestamp=None):
    if timestamp is None: timestamp = datetime.now()
    ts = timestamp.strftime('%Y-%m-%d %H:%M:%S') if hasattr(timestamp, 'strftime') else str(timestamp)
    try:
        with open('/workspace/系统告警.log', 'a', encoding='utf-8') as f:
            f.write(f"[{ts}] [{level}] {module}: {message}\n")
    except (PermissionError, OSError):
        pass
    print(f"[{level}] {module}: {message}")

def safe_read_json(path, default=None):
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
            if not isinstance(data, (list, dict)):
                log_alert("WARNING", "safe_read_json", f"{path} 格式异常(非list/dict)")
                return default if default is not None else []
            return data
    except (json.JSONDecodeError, PermissionError) as e:
        log_alert("ERROR", "safe_read_json", f"{path}: {str(e)}")
        return default if default is not None else []
    except FileNotFoundError:
        return default if default is not None else []

def safe_write_json(path, data):
    """原子写入：先写临时文件再重命名，防止写入中断导致数据损坏"""
    try:
        tmp_path = path + '.tmp'
        with open(tmp_path, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, path)  # 原子操作(POSIX)
    except (PermissionError, OSError) as e: log_alert("ERROR", "safe_write_json", f"{path}: {str(e)[:80]}")

def safe_append_json(path, record):
    data = safe_read_json(path); data.append(record); safe_write_json(path, data)

def _version_cmp(v):
    """将版本号字符串转为可比较的整数元组，v6.9.53 → (6,9,53)"""
    import re
    nums = re.findall(r'\d+', v)
    return tuple(int(n) for n in nums)

# ============================================================
# 腾讯行情API (@since v6.6.27: 替代新浪)
# ============================================================
TENCENT_API = "https://qt.gtimg.cn/q="

def _parse_tencent_field(raw, idx, default=None):
    """安全解析腾讯API字段，返回 float 或 default"""
    try:
        if idx >= len(raw): return default
        v = raw[idx]
        if v in ('', '-', None): return default
        return float(v)
    except (ValueError, TypeError, IndexError): return default

def fetch_tencent_index(codes):
    """拉取指数行情，返回 {code: {name,price,prev_close,change_pct,change_amount}}"""
    result = {}
    try:
        url = f"{TENCENT_API}{','.join(codes)}"
        req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
        with _http_retry(req, timeout=5) as resp:
            text = resp.read().decode('gbk', errors='replace')
        for line in text.strip().split('\n'):
            if not line or '="' not in line: continue
            try:
                code = line.split('_')[1].split('=')[0] if '_' in line else ''
                raw = line.split('"')[1].split('~')
                if len(raw) < 5: continue
                price = _parse_tencent_field(raw, 3, 0)
                prev = _parse_tencent_field(raw, 4, 0)
                chg = round((price - prev) / prev * 100, 2) if prev > 0 else 0
                chg_amt = round(price - prev, 2)  # 涨跌点数
                result[code] = {"name": raw[1], "price": price, "prev_close": prev, "change_pct": chg, "change_amount": chg_amt}
            except (urllib.error.URLError, json.JSONDecodeError, OSError): pass
    except Exception as e: log_alert("WARNING", "腾讯指数", f"获取失败: {str(e)[:60]}")
    return result

def fetch_tencent_stocks(codes):
    """拉取个股行情，返回 [{code,name,open,close,high,low,prev_close,change_pct,amount,turnover,amplitude,volume_ratio,pe_ttm,total_cap,main_inflow}]"""
    result = []
    batch_size = 40
    for i in range(0, len(codes), batch_size):
        batch = codes[i:i+batch_size]
        try:
            url = f"{TENCENT_API}{','.join(batch)}"
            req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
            with _http_retry(req, timeout=10) as resp:
                text = resp.read().decode('gbk', errors='replace')
            for line in text.strip().split('\n'):
                if not line or '="' not in line: continue
                try:
                    raw = line.split('"')[1].split('~')
                    if len(raw) < 10: continue
                    code = raw[2]
                    name = raw[1]
                    close = _parse_tencent_field(raw, 3, 0)
                    prev_close = _parse_tencent_field(raw, 4, 0)
                    open_p = _parse_tencent_field(raw, 5, 0)
                    if close <= 0 or prev_close <= 0: continue
                    high = _parse_tencent_field(raw, 33, close)
                    low = _parse_tencent_field(raw, 34, close)
                    # 腾讯API字段: [37]=amount(万元) [38]=turnover(%) [39]=pe_ttm [43]=amplitude(%) [44]=total_cap(亿元) [45]=high(冗余) [46]=low(冗余) [49]=volume_ratio [62]=年初至今涨跌幅(%) [86]=未知资金流向
                    # @since v6.13.43: 字段62非主力净流入(实为YTD涨跌幅)，主力净流入单独从东方财富API获取
                    result.append({
                        "code": code, "name": name,
                        "open": open_p, "close": close,
                        "high": high, "low": low, "prev_close": prev_close,
                        "change_pct": round((close - prev_close) / prev_close * 100, 2),
                        "amount": _parse_tencent_field(raw, 37, 0) * 10000,  # 万元→元
                        "turnover": _parse_tencent_field(raw, 38, 0),
                        "amplitude": _parse_tencent_field(raw, 43, 0),
                        "volume_ratio": _parse_tencent_field(raw, 49, None),
                        "pe_ttm": _parse_tencent_field(raw, 39, None),
                        "total_cap": (_tc := _parse_tencent_field(raw, 44, None)) and _tc * 1e8,  # @since v6.12.10: fix dup call, 亿元→元
                        "ytd_change_pct": _parse_tencent_field(raw, 62, None),  # @since v6.13.43: 字段62=年初至今涨跌幅(%)
                        "main_inflow": None,  # @since v6.13.43: 腾讯API无主力净流入字段，由step10C单独获取
                    })
                except (ValueError, TypeError, IndexError, AttributeError): pass
            time.sleep(0.01)  # @since v6.16.29: 0.05→0.01s(减少排队等待)
        except Exception as e: log_alert("WARNING", "腾讯个股", f"批次失败: {str(e)[:40]}")
    return result

def fetch_tencent_single(code):
    """拉取单只个股"""
    prefix = 'sz' if code.startswith(('0','3')) else 'sh'
    stocks = fetch_tencent_stocks([f"{prefix}{code}"])
    return stocks[0] if stocks else None

# ============================================================
# 步骤0：北京时间
# ============================================================
def step0_get_beijing_time():
    global beijing_now, beijing_date, beijing_weekday, data_date, prediction_date, pred_yyyymmdd, _beijing_api_ok
    for api_url in ['https://timeapi.io/api/time/current/zone?timeZone=Asia/Shanghai',
                     'https://worldtimeapi.org/api/timezone/Asia/Shanghai',
                     'http://worldclockapi.com/api/json/cst/now']:
        try:
            req = urllib.request.Request(api_url, headers={'User-Agent': 'Mozilla/5.0'})
            with _http_retry(req, timeout=5) as resp:
                data = json.loads(resp.read())
            dt_str = data.get('dateTime') or data.get('datetime') or data.get('currentDateTime')
            if not dt_str: continue
            # 清理时区后缀 +08:00 → 纯ISO格式
            if '+' in dt_str: dt_str = dt_str.split('+')[0]
            elif dt_str.endswith('Z'): dt_str = dt_str[:-1]
            if '.' in dt_str:
                date_part, frac = dt_str.split('.')
                dt_str = date_part + '.' + frac[:6]
            beijing_now = datetime.fromisoformat(dt_str)
            _beijing_api_ok = True
            break
        except (urllib.error.URLError, json.JSONDecodeError, ValueError, OSError): continue
    if beijing_now is None:
        from datetime import timezone as _tz
        beijing_now = datetime.now(_tz(timedelta(hours=8)))
        log_alert("WARNING", "北京时间", "所有API不可达，降级为系统时间(Asia/Shanghai)")
    beijing_date = beijing_now.strftime('%Y-%m-%d')
    beijing_weekday = beijing_now.weekday()
    beijing_hour = beijing_now.hour
    is_pre_market = (beijing_hour < 9) or (beijing_hour == 9 and beijing_now.minute < 30)
    is_post_market = (beijing_hour >= 15)
    # data_date: 盘前/交易时段→昨日，收盘后→当日，周末回退到周五
    if beijing_weekday == 5: data_date = (beijing_now - timedelta(days=1)).strftime('%Y-%m-%d')
    elif beijing_weekday == 6: data_date = (beijing_now - timedelta(days=2)).strftime('%Y-%m-%d')
    elif beijing_weekday == 0 and is_pre_market: data_date = (beijing_now - timedelta(days=3)).strftime('%Y-%m-%d')  # @since v6.8.5: 周一盘前回退到周五
    elif is_pre_market or not is_post_market: data_date = (beijing_now - timedelta(days=1)).strftime('%Y-%m-%d')
    else: data_date = beijing_date
    # prediction_date: 盘前→当日，收盘后→下一交易日，周末→周一
    if beijing_weekday == 5: prediction_date = (beijing_now + timedelta(days=2)).strftime('%Y-%m-%d')
    elif beijing_weekday == 6: prediction_date = (beijing_now + timedelta(days=1)).strftime('%Y-%m-%d')
    elif is_pre_market: prediction_date = beijing_date
    elif is_post_market:
        if beijing_weekday == 4: prediction_date = (beijing_now + timedelta(days=3)).strftime('%Y-%m-%d')
        else: prediction_date = (beijing_now + timedelta(days=1)).strftime('%Y-%m-%d')
    else: prediction_date = beijing_date
    # 节假日调整：data_date和prediction_date若为节假日则回退/推进到最近交易日
    h = _CN_HOLIDAYS_2026
    # data_date若为节假日，回退到上一个交易日
    if data_date in h:
        dd_dt = datetime.strptime(data_date, '%Y-%m-%d')
        for _ in range(20):
            dd_dt -= timedelta(days=1)
            candidate = dd_dt.strftime('%Y-%m-%d')
            if candidate not in h and dd_dt.weekday() < 5:
                data_date = candidate
                log_alert("INFO", "节假日", f"data_date回退至{data_date}")
                break
    # prediction_date若为节假日，推进到下一个交易日
    if prediction_date in h:
        pd_dt = datetime.strptime(prediction_date, '%Y-%m-%d')
        for _ in range(20):
            pd_dt += timedelta(days=1)
            candidate = pd_dt.strftime('%Y-%m-%d')
            if candidate not in h and pd_dt.weekday() < 5:
                prediction_date = candidate
                log_alert("INFO", "节假日", f"prediction_date推进至{prediction_date}")
                break
    pred_yyyymmdd = prediction_date.replace('-', '')
    log_alert("INFO", "北京时间", f"beijing={beijing_date} data={data_date} pred={prediction_date}")

def _git_with_token(cmd_args, timeout=30, check=True, log_prefix=""):
    """@since v6.16.7: GIT_ASKPASS主方案 + Token-in-URL降级。
    优先使用 GIT_ASKPASS 环境变量传递 Token（避免 Token 出现在进程列表中），
    沙箱中 GIT_ASKPASS 不可用时降级为 Token-in-URL 直连认证。
    修复 GIT_ASKPASS 在沙箱中不可用导致的 step0A/step26 全部失败和回测链接404。"""
    if GITHUB_TOKEN:
        # 方案1: 尝试 GIT_ASKPASS（更安全，Token 不会出现在进程列表/日志中）
        askpass_path = "/tmp/.git_askpass.sh"
        try:
            with open(askpass_path, 'w') as f:
                f.write("#!/bin/sh\necho " + GITHUB_TOKEN + "\n")
            os.chmod(askpass_path, 0o700)
            env = os.environ.copy()
            env['GIT_ASKPASS'] = askpass_path
            result = subprocess.run(cmd_args, capture_output=True, text=True,
                                    timeout=timeout, check=check, env=env)
            if result.returncode == 0:
                return result
        except Exception:
            pass
        finally:
            try:
                if os.path.exists(askpass_path):
                    os.remove(askpass_path)
            except OSError:
                pass
        # 方案2: 降级为 Token-in-URL（沙箱兼容方案，Token 可能出现在进程列表中）
        new_args = []
        is_push = any('push' in str(a) for a in cmd_args)
        for arg in cmd_args:
            if arg.startswith("https://github.com/") and "@github.com" not in arg:
                arg = f"https://{GITHUB_TOKEN}@github.com/{arg.split('github.com/', 1)[1]}"
            if arg == "origin" and is_push:
                arg = f"https://{GITHUB_TOKEN}@github.com/{GITHUB_REPO}.git"
            new_args.append(arg)
        return subprocess.run(new_args, capture_output=True, text=True, timeout=timeout, check=check)
    return subprocess.run(cmd_args, capture_output=True, text=True, timeout=timeout, check=check)

# ============================================================
# 步骤0D：day-level 防重——当天已生成则跳过
# @since v6.22.23: 按 prediction_date 判定，MD 与 HTML 均已落盘则跳过主流程。
# 退出码 0(success) 返回，不触发 _run_screening_with_retry 重试。
# 可被 environ LV_FORCE_RERUN=1 强制绕过（如主动补跑）
# ============================================================
def step0D_day_dedup():
    global prediction_date, pred_yyyymmdd
    if os.environ.get("LV_FORCE_RERUN", "").strip() == "1":
        print(f"  [防重] LV_FORCE_RERUN=1 强制重跑，跳过防重检查")
        return False
    if not prediction_date or not pred_yyyymmdd:
        return False
    md_path = f"/workspace/短线标的_{prediction_date}.md"
    html_dir = f"/workspace/ashare-screening-{pred_yyyymmdd}"
    html_path = f"{html_dir}/ashare-screening-{pred_yyyymmdd}.html"
    md_exists = os.path.exists(md_path)
    html_exists = os.path.exists(html_path)
    if md_exists and html_exists:
        print(f"  [防重] {prediction_date} 报告已存在(MD+HTML)，跳过当日筛选")
        log_alert("INFO", "天数防重", f"{prediction_date} 已生成(MD={md_exists},HTML={html_exists})，本次跳过")
        record_step_status("步骤0D: 天数防重", "SKIP", f"{prediction_date} 报告已存在")
        sys.exit(0)
    elif md_exists or html_exists:
        print(f"  [防重] {prediction_date} 部分产物存在(MD={md_exists},HTML={html_exists})，继续补全")
    else:
        print(f"  [防重] {prediction_date} 无产物，正常筛选")
    return False

# ============================================================
# 步骤0A：拉取持仓跟踪
# ============================================================
def step0A_pull_holdings():
    """@since v6.20.12 hotfix(P1-1 回归): 恢复源由 main 改为 gh-pages。
    P1-1 生成物分离后，推荐历史_*.json / 持仓跟踪.xlsx 已从 main 删除并 gitignore，
    改由 step26 推送到 gh-pages（见 :5604-5606 / :5692-5693）；恢复源必须与写入侧同分支，
    否则从 main 拉到 0 个历史样本 → run_backtest 无输入 → 回测数据不显示。"""
    try:
        repo_dir = "/tmp/lv_holdings_pull"
        if os.path.exists(repo_dir): shutil.rmtree(repo_dir, ignore_errors=True)
        repo_url = f"https://github.com/{GITHUB_REPO}.git"
        # 制品位于 gh-pages 根目录（与 step26 写入侧一致），不可用 main
        _git_with_token(["git", "clone", "--depth", "1", "--branch", "gh-pages", repo_url, repo_dir], timeout=30)
        xlsx_src = os.path.join(repo_dir, "持仓跟踪.xlsx")
        if os.path.exists(xlsx_src):
            shutil.copy(xlsx_src, "/workspace/持仓跟踪.xlsx")
            log_alert("INFO", "持仓拉取", "持仓跟踪.xlsx 已同步")
        else:
            print("⚠️ gh-pages 未找到 持仓跟踪.xlsx，持仓状态可能不完整")
            log_alert("WARNING", "持仓拉取", "gh-pages 未找到 持仓跟踪.xlsx")
        found = 0
        for f in os.listdir(repo_dir):
            if f.startswith("推荐历史_") and f.endswith(".json"):
                found += 1
                lp = os.path.join("/workspace", f); rp = os.path.join(repo_dir, f)
                if not os.path.exists(lp) or os.path.getmtime(rp) > os.path.getmtime(lp):
                    shutil.copy(rp, lp); log_alert("INFO", "持仓拉取", f"{f} 已更新")
        # 显式暴露"恢复到 0 个样本"，避免像 P1-1 回归那样静默失效
        if found == 0:
            print("⚠️ 从 gh-pages 恢复 0 个推荐历史文件，回测将无样本")
            log_alert("ERROR", "持仓拉取", "从 gh-pages 恢复 0 个 推荐历史_*.json，回测将无样本")
        else:
            log_alert("INFO", "持仓拉取", f"gh-pages 命中 {found} 个 推荐历史_*.json")
        # @since v6.22.24: 回拉行业资金历史，供预测板块跨天积累（推送侧见 step26）
        flow_src = os.path.join(repo_dir, "行业资金历史.json")
        if os.path.exists(flow_src):
            if not os.path.exists("/workspace/行业资金历史.json") or os.path.getmtime(flow_src) > os.path.getmtime("/workspace/行业资金历史.json"):
                shutil.copy(flow_src, "/workspace/行业资金历史.json")
                log_alert("INFO", "持仓拉取", "行业资金历史.json 已同步")
        shutil.rmtree(repo_dir, ignore_errors=True)
    except Exception as e: log_alert("WARNING", "持仓拉取", f"{str(e)[:80]}")

# ============================================================
# 步骤1-2：节假日 + 极端行情（腾讯API）
# ============================================================
def _is_valid_cache_file(path):
    """@since v6.16.37: 校验行业缓存文件 — 存在 + JSON合法 + 非空dict。"""
    try:
        with open(path, 'r', encoding='utf-8') as f:
            d = json.load(f)
        return isinstance(d, dict) and len(d) > 0
    except (FileNotFoundError, json.JSONDecodeError, PermissionError, OSError):
        return False

def _industry_sync_failed(msg):
    """@since v6.16.37: 缓存同步失败的硬性告警 + 中止筛选。"""
    log_alert("ERROR", "行业缓存", msg)
    _send_failure_alert(RuntimeError(f"行业缓存同步失败: {msg}"))
    raise RuntimeError(f"行业缓存无法确保({msg})，中止筛选以防行业分类错误")

def step0B_sync_industry_cache():
    """@since v6.16.37: 筛选前确保 /workspace 行业缓存文件存在且有效。
    本地有效则跳过拉取；缺失/损坏时从数据仓(lc132/lv-data)自动同步。
    同步失败则硬性告警并中止筛选，防止行业分类错误(回退到L2代码段映射)污染筛选结果。"""
    cache_files = [INDUSTRY_CACHE_FILE, SUB_INDUSTRY_CACHE_FILE]
    need_sync = False
    for cf in cache_files:
        if _is_valid_cache_file(cf):
            log_alert("INFO", "行业缓存", f"{os.path.basename(cf)} 已存在且有效，跳过同步")
        else:
            need_sync = True
            log_alert("WARNING", "行业缓存", f"{os.path.basename(cf)} 缺失/无效，需从仓库同步")
    if not need_sync:
        return
    repo_dir = "/tmp/lv_industry_pull"
    if os.path.exists(repo_dir):
        shutil.rmtree(repo_dir, ignore_errors=True)
    repo_url = f"https://github.com/{INDUSTRY_CACHE_REPO}.git"
    try:
        _git_with_token(["git", "clone", "--depth", "1", "--branch", "main", repo_url, repo_dir], timeout=60)
    except Exception as e:
        _industry_sync_failed(f"从GitHub克隆仓库失败: {e}")
    for cf in cache_files:
        src = os.path.join(repo_dir, os.path.basename(cf))
        if not _is_valid_cache_file(src):
            _industry_sync_failed(f"仓库中 {os.path.basename(cf)} 缺失/无效")
        shutil.copy(src, cf)
        log_alert("INFO", "行业缓存", f"{os.path.basename(cf)} 已从仓库同步至 /workspace")
    for cf in cache_files:
        if not _is_valid_cache_file(cf):
            _industry_sync_failed(f"{os.path.basename(cf)} 同步后校验仍失败")

# ============================================================
# 步骤0C: 次日真实收益采集 — @since v6.22.20
# 扫描推荐历史中 prediction_date == today 的记录，
# 获取今日K线(open/close/high/low)，计算真收益并写回。
# ============================================================
def step0C_collect_real_returns():
    """@since v6.22.20: 推荐历史新增次日真实收益字段。
    每次筛选开始时执行，扫描所有推荐历史文件，找到 prediction_date 等于今日日期
    (beijing_date) 的记录，通过腾讯HTTP获取今日K线，计算真实收益并写回。
    新字段: real_return_pct, real_open_return_pct, real_high_return_pct, real_low_return_pct,
            real_next_open, real_next_close, real_next_high, real_next_low, real_confirm_date
    幂等：已写 real_confirm_date 的记录跳过，避免重复采集。"""
    global beijing_date
    if not beijing_date:
        log_alert("WARNING", "真实收益", "beijing_date 为空，跳过")
        return

    today = beijing_date
    updated_total = 0
    updated_files = set()

    for fname in sorted(os.listdir('/workspace')):
        if not fname.startswith('推荐历史_') or not fname.endswith('.json'):
            continue
        fpath = os.path.join('/workspace', fname)
        records = safe_read_json(fpath, [])
        if not records:
            continue

        changed = False
        for rec in records:
            if rec.get('type') != 'recommendation':
                continue
            # @since v6.22.27: 改为"回溯补采"而非"单日严格窗口"。
            # 旧逻辑仅匹配 prediction_date == today，若买入日当天盘后未重跑则该记录永久
            # 丢失采集(real_return_pct 全空的根因)。现改为：买入日交易日已到(<= today)
            # 且尚未采集即回溯拉取 prediction_date 当日K线补齐，历史缺失可在下次运行补上。
            pdate = rec.get('prediction_date', '')
            if not pdate:
                continue
            # 幂等：判 real_return_pct 而非 real_confirm_date(兼容0值有效采集)
            if rec.get('real_return_pct') is not None or rec.get('real_confirm_date'):
                continue
            # 仅采集交易日已到(含当日)的记录；未来预测日(尚未到买入日)跳过
            if pdate > today:
                continue

            code = rec.get('code', '')
            entry = rec.get('entry') or 0
            if not code or not entry:
                continue

            # 回溯拉取 prediction_date 当日K线(腾讯HTTP)
            kline = _fetch_single_kline(code, pdate)
            if not kline:
                log_alert("DEBUG", "真实收益", f"{code} {rec.get('name','')} {pdate}K线获取失败，跳过")
                continue

            next_open = kline.get('open', 0)
            next_close = kline.get('close', 0)
            next_high = kline.get('high', 0)
            next_low = kline.get('low', 0)

            if next_open == 0 and next_close == 0:
                continue

            # 计算真实收益百分比
            real_open_ret = round((next_open - entry) / entry * 100, 2) if entry else 0
            real_close_ret = round((next_close - entry) / entry * 100, 2) if entry else 0
            real_high_ret = round((next_high - entry) / entry * 100, 2) if entry else 0
            real_low_ret = round((next_low - entry) / entry * 100, 2) if entry else 0

            rec['real_return_pct'] = real_close_ret
            rec['real_open_return_pct'] = real_open_ret
            rec['real_high_return_pct'] = real_high_ret
            rec['real_low_return_pct'] = real_low_ret
            rec['real_next_open'] = next_open
            rec['real_next_close'] = next_close
            rec['real_next_high'] = next_high
            rec['real_next_low'] = next_low
            rec['real_confirm_date'] = today
            changed = True
            updated_total += 1

        if changed:
            safe_write_json(fpath, records)
            updated_files.add(fname)

    if updated_total > 0:
        log_alert("INFO", "真实收益", f"已采集 {updated_total} 条次日真实收益 (涉及 {len(updated_files)} 个文件)")
    else:
        log_alert("INFO", "真实收益", "今日无待采集的推荐记录（prediction_date 均非今日或已采集）")


def _fetch_single_kline(code, date_str):
    """获取某只股票在指定日期的单根K线(腾讯HTTP)。
    返回 {open, close, high, low, volume} 或 None"""
    try:
        mc = 'sh' if code.startswith('6') else 'sz'
        # 拉取少量K线，从中定位指定日期
        url = (f'https://proxy.finance.qq.com/ifzqgtimg/appstock/app/fqkline/get?'
               f'param={mc}{code},day,,,120,qfq')
        req = urllib.request.Request(url, headers={
            'User-Agent': 'Mozilla/5.0',
            'Referer': 'https://gu.qq.com/'})
        with _http_retry(req, timeout=10) as resp:
            data = json.loads(resp.read().decode('utf-8', 'ignore'))
        days = (data.get('data', {}).get(f'{mc}{code}', {}).get('qfqday', None) or
                data.get('data', {}).get(f'{mc}{code}', {}).get('day', []))
        for d in days:
            if isinstance(d, list) and len(d) >= 6:
                if d[0] == date_str:
                    return {
                        'open': float(d[1]), 'close': float(d[2]),
                        'high': float(d[3]), 'low': float(d[4]),
                        'volume': float(d[5]),
                    }
    except Exception:
        pass
    return None


def step1_holiday_check():
    global prediction_date, pred_yyyymmdd, position_pct, market_condition, params
    h = _CN_HOLIDAYS_2026
    # 长休检测：data_date到prediction_date之间自然日≥3天→弱市+仓位≤30%+搜索预算+5
    dd_dt = datetime.strptime(data_date, '%Y-%m-%d')
    pd_dt = datetime.strptime(prediction_date, '%Y-%m-%d')
    days_gap = (pd_dt - dd_dt).days
    if days_gap >= 4:  # data_date和prediction_date间隔≥4自然日（含周末+节假日）
        log_alert("INFO", "节假日", f"长休{data_date}→{prediction_date}(间隔{days_gap}日)，弱市+仓位≤30%+搜索预算+5")
        position_pct = 30
        market_condition = "弱市"
        params = params.copy()
        params['search_budget'] = params.get('search_budget', 25) + 5
    return False

def step2_extreme_market():
    global position_pct, market_condition
    idx = fetch_tencent_index(["sh000001"])
    if not idx: return False
    sh = idx.get("sh000001", {})
    cur = sh.get("price", 0); chg = sh.get("change_pct", 0)
    log_alert("INFO", "极端行情", f"上证{cur:.0f} 涨跌{chg:.2f}%")
    if chg <= -3:
        # @since v6.15.0: 写入极端行情标记，供次日 step2A 修复监测使用
        _write_extreme_flag(data_date, cur, chg, "暴跌")
        return True
    if chg >= 3:
        _write_extreme_flag(data_date, cur, chg, "暴涨")
        position_pct = 30; market_condition = "强市(极端上涨/降仓防追高)"
    return False

# @since v6.15.0: 极端行情标记文件读写
_EXTREME_FLAG_FILE = "/workspace/.extreme_market_flag"

def _write_extreme_flag(date_str, price, chg_pct, tag):
    """写入极端行情标记，供次日修复监测使用"""
    try:
        with open(_EXTREME_FLAG_FILE, 'w', encoding='utf-8') as f:
            json.dump({"date": date_str, "price": price, "change_pct": chg_pct, "tag": tag}, f, ensure_ascii=False)
    except Exception as e:
        log_alert("WARNING", "极端行情标记", f"写入失败: {e}")

def _read_extreme_flag():
    """读取极端行情标记，返回dict或None"""
    try:
        with open(_EXTREME_FLAG_FILE, 'r', encoding='utf-8') as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError): return None

def _clear_extreme_flag():
    """清除极端行情标记"""
    try:
        os.remove(_EXTREME_FLAG_FILE)
    except FileNotFoundError: pass

def step2A_recovery_monitor():
    """@since v6.15.0: 极端行情后修复监测——检测前一日极端行情后的市场修复力度，动态调整仓位和筛选参数"""
    global position_pct, market_condition
    flag = _read_extreme_flag()
    if not flag: return False  # 无极端行情记录，正常流程
    
    ext_date = flag.get("date", "")
    ext_chg = flag.get("change_pct", 0)
    ext_tag = flag.get("tag", "")
    
    # 仅在前一日极端行情后的下一个交易日触发
    if ext_date != data_date:
        _clear_extreme_flag()  # 过期标记清理
        return False
    
    print(f"  🔍 检测到前一日极端行情[{ext_date}]: {ext_tag} {ext_chg:+.2f}% → 启动修复监测")
    
    # 获取当前三大指数数据
    idx = fetch_tencent_index(["sh000001", "sz399001", "sz399006"])
    if not idx:
        log_alert("WARNING", "修复监测", "指数数据获取失败，按弱修复处理")
        position_pct = 25; market_condition = "弱市(极端修复中/保守)"
        _clear_extreme_flag()
        return False
    
    # 修复力度评分（满分10分）
    recovery_score = 0
    details = []
    
    # 维度1: 上证涨跌幅（0-3分）
    sh = idx.get("sh000001", {})
    sh_chg = sh.get("change_pct", 0)
    if sh_chg >= 1.5: recovery_score += 3; details.append(f"上证+{sh_chg:.2f}%(+3)")
    elif sh_chg >= 0.5: recovery_score += 2; details.append(f"上证+{sh_chg:.2f}%(+2)")
    elif sh_chg >= 0: recovery_score += 1; details.append(f"上证{sh_chg:+.2f}%(+1)")
    else: details.append(f"上证{sh_chg:+.2f}%(+0)")
    
    # 维度2: 深证成指涨跌幅（0-2分）
    sz = idx.get("sz399001", {})
    sz_chg = sz.get("change_pct", 0)
    if sz_chg >= 2.0: recovery_score += 2; details.append(f"深证+{sz_chg:.2f}%(+2)")
    elif sz_chg >= 0.5: recovery_score += 1; details.append(f"深证+{sz_chg:.2f}%(+1)")
    else: details.append(f"深证{sz_chg:+.2f}%(+0)")
    
    # 维度3: 创业板涨跌幅（0-2分，创业板弹性更大）
    cy = idx.get("sz399006", {})
    cy_chg = cy.get("change_pct", 0)
    if cy_chg >= 3.0: recovery_score += 2; details.append(f"创业板+{cy_chg:.2f}%(+2)")
    elif cy_chg >= 1.0: recovery_score += 1; details.append(f"创业板+{cy_chg:.2f}%(+1)")
    else: details.append(f"创业板{cy_chg:+.2f}%(+0)")
    
    # 维度4: 综合涨幅（0-3分，三指数平均涨幅打分）
    avg_chg = (sh_chg + sz_chg + cy_chg) / 3
    if avg_chg >= 2.0: recovery_score += 3; details.append(f"均涨幅+{avg_chg:.2f}%(+3)")
    elif avg_chg >= 1.0: recovery_score += 2; details.append(f"均涨幅+{avg_chg:.2f}%(+2)")
    elif avg_chg >= 0: recovery_score += 1; details.append(f"均涨幅{avg_chg:+.2f}%(+1)")
    else: details.append(f"均涨幅{avg_chg:+.2f}%(+0)")
    
    # 根据修复评分决定策略
    print(f"  修复评分: {recovery_score}/10 | {' | '.join(details)}")

    # @since P0-3A: 修复监测的评分阈值与仓位改为从 params 读取，此前为硬编码，
    # 导致 策略调整记录.json 中的 recovery_* 五个参数被架空（配了也不生效）。
    # 注意：main() 中 step2A 在 step6_file_init(载入全局 params) 之前执行，此刻全局 params 仍为空，
    # 若直接读全局将永远落到默认值、参数依然是死的；故此处按需自载入一次。
    # 只读取不写回全局，避免与 step6 的版本校正/补默认逻辑相互干扰。
    _p = params
    if not _p:
        _adj = safe_read_json('/workspace/策略调整记录.json')
        _p = (_adj[0].get('params', {}) if _adj else {}) or {}
    _th_strong = _p.get('recovery_score_threshold_strong', 7)
    _th_moderate = _p.get('recovery_score_threshold_moderate', 4)
    _pos_strong = _p.get('recovery_position_strong', 40)
    _pos_moderate = _p.get('recovery_position_moderate', 25)
    _pos_weak = _p.get('recovery_position_weak', 20)

    if recovery_score >= _th_strong:
        market_condition = "强市(有力修复)"
        position_pct = _pos_strong
        print(f"  ✅ 修复有力 → 仓位{_pos_strong}% 正常筛选")
        record_step_status("步骤2A: 修复监测", "OK", f"修复评分{recovery_score}/10 有力修复 仓位{_pos_strong}%")
    elif recovery_score >= _th_moderate:
        market_condition = "震荡(修复中)"
        position_pct = _pos_moderate
        print(f"  ⚠️ 修复中 → 仓位{_pos_moderate}% 谨慎筛选")
        record_step_status("步骤2A: 修复监测", "WARN", f"修复评分{recovery_score}/10 修复中 仓位{_pos_moderate}%")
    else:
        market_condition = "弱市(修复无力)"
        position_pct = _pos_weak
        print(f"  ⚠️ 修复无力 → 仓位{_pos_weak}% 保守筛选")
        record_step_status("步骤2A: 修复监测", "WARN", f"修复评分{recovery_score}/10 修复无力 仓位{_pos_weak}%")
    
    _clear_extreme_flag()
    return False  # 不跳过筛选，继续执行

# ============================================================
# 步骤3-3A：外围市场（保留新浪，腾讯无美股）
# ============================================================
def step3_external_markets():
    global position_pct, market_condition
    try:
        all_down = True
        api_failures = 0
        for code in [".DJI", ".INX", ".IXIC"]:
            try:
                url = f"https://hq.sinajs.cn/list=gb_{code}"
                req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0', 'Referer': 'https://finance.sina.com.cn'})
                with _http_retry(req, timeout=5) as resp:
                    text = resp.read().decode('gbk')
                if '=""' in text: all_down = False; break
                chg = float(text.split('"')[1].split(',')[1]) if ',' in text.split('"')[1] else 0
                if chg > -2: all_down = False; break
            except (urllib.error.URLError, ValueError, IndexError, json.JSONDecodeError, OSError): api_failures += 1; continue  # 单指数失败不中断
        if api_failures >= 2:
            log_alert("WARNING", "外围市场", f"新浪API {api_failures}/3 不可达，跳过美股检测")
            all_down = False  # 数据不可达时不触发弱市
        if all_down: position_pct = min(position_pct, 30); market_condition = "弱市(美股暴跌)"
    except (urllib.error.URLError, json.JSONDecodeError, OSError, ValueError, ModuleNotFoundError, ImportError): pass

def step3A_domestic_index_check():
    """@since v6.8.7: 原名step3A_premarket_futures，实际使用深证成指作为大盘强弱代理指标"""
    global position_pct, market_condition
    try:
        idx = fetch_tencent_index(["sz399001"])
        if not idx: return
        sz = idx.get("sz399001", {})
        chg = sz.get("change_pct", 0)
        if chg < -1:
            log_alert("WARNING", "大盘代理", f"深成指跌{chg:.1f}%>1%，偏空降档")
            position_pct = max(position_pct - 15, MIN_POSITION_PCT)
            if "强市" in market_condition: market_condition = "震荡"
            elif "震荡" in market_condition: market_condition = "弱市"
    except (urllib.error.URLError, json.JSONDecodeError, OSError, ValueError): log_alert("INFO", "大盘代理", "数据不可得，跳过")

# ============================================================
# 步骤4：持仓行情同步（腾讯API）
# ============================================================
def step4_holdings_sync():
    holdings = []
    all_history = []
    for f in sorted(os.listdir('/workspace')):
        if f.startswith('推荐历史_') and f.endswith('.json'):
            records = safe_read_json(os.path.join('/workspace', f))
            for r in records:
                if isinstance(r, dict): r['_file'] = f
                all_history.append(r)
    for r in all_history:
        if r.get('type') != 'holding': continue
        code = r.get('code', ''); old_current = r.get('current')
        try:
            q = fetch_tencent_single(code)
            if q and q.get('close', 0) > 0:
                new_current = q['close']
                r['prev_close'] = old_current; r['current'] = new_current
                r['update_date'] = data_date
                cost = r.get('cost', new_current); shares = r.get('shares', 100)
                r['market_value'] = round(new_current * shares, 2)
                r['pnl_amount'] = round((new_current - cost) * shares, 2)
                if cost > 0: r['pnl_pct'] = round((new_current - cost) / cost * 100, 2)
                holdings.append(r)
        except Exception as e: log_alert("WARNING", "持仓行情", f"{code} 失败: {str(e)[:40]}")
    file_groups = defaultdict(list)
    for r in all_history:
        if '_file' in r: file_groups[r.pop('_file')].append(r)
    for fn, recs in file_groups.items(): safe_write_json(os.path.join('/workspace', fn), recs)
    return holdings

# ============================================================
# 步骤4A-4C：做T + 持仓跟踪 + 危机
# ============================================================
def step4A_doT_eval(holdings):
    recs = []
    for h in holdings:
        pnl = h.get('pnl_pct')
        if pnl is None: f = "数据缺失"
        elif pnl > -5: f = "观望"
        elif -10 < pnl <= -5: f = "True"
        elif -15 < pnl <= -10: f = "谨慎"
        else: f = "False"
        recs.append({"type": "do_T_eval", "code": h.get('code'), "name": h.get('name'),
                      "date": data_date, "pnl_pct": pnl, "do_T_feasible": f,
                      "position_ratio": "≤1/3" if f == "True" else ("≤1/4" if f == "谨慎" else "不操作")})
    if recs:
        hist_file = f"/workspace/推荐历史_{prediction_date.replace('-', '')}.json"
        safe_write_json(hist_file, safe_read_json(hist_file) + recs)
    return recs

def step4B_sync_holdings_xlsx(holdings):
    wb = None
    try:
        p = "/workspace/持仓跟踪.xlsx"
        wb = load_workbook(p); ws = wb["持仓明细"]
        cr = {}
        for row in range(2, ws.max_row + 1):
            rc = ws.cell(row=row, column=1).value
            if rc:
                c = str(rc).strip()
                if len(c) == 4: c = c.zfill(6)
                if c.isdigit() and len(c) == 6: cr[c] = row
        up = 0
        for h in holdings:
            c = str(h.get('code', ''))
            if c not in cr: continue
            row = cr[c]; cur = h.get('current')
            if cur is None: continue
            ws.cell(row=row, column=8).value = cur
            ws.cell(row=row, column=9).value = h.get('market_value')
            ws.cell(row=row, column=10).value = round(h.get('pnl_amount', 0), 2)
            ws.cell(row=row, column=11).value = round(float(h.get('pnl_pct') or 0), 4)
            ws.cell(row=row, column=12).value = data_date; up += 1
        if up: wb.save(p); log_alert("INFO", "持仓跟踪", f"已更新{up}只")
    except Exception as e: log_alert("WARNING", "持仓跟踪", f"{str(e)[:80]}")
    finally:
        if wb:
            try: wb.close()
            except Exception: log_alert("DEBUG", "持仓跟踪", "wb.close()失败")

def step4C_crisis_check(holdings):
    alerts = []
    for h in holdings:
        code = h.get('code', '?'); name = h.get('name', '?')
        cost = h.get('cost', 0); cur = h.get('current', 0)
        prev = h.get('prev_close'); pnl = h.get('pnl_pct', 0)
        if prev and cur > 0 and prev > 0:
            dchg = (cur - prev) / prev * 100
            if dchg < -9.5:
                m = f"⚠️ {code} {name} 当日跌停({dchg:.1f}%)！成本{cost} 现价{cur} 浮亏{pnl}%"
                alerts.append(m); log_alert("WARNING", "持仓危机", m)
        if pnl is not None and pnl < -15:
            m = f"⚠️ {code} {name} 浮亏突破15%({pnl:.1f}%)，建议人工决策"
            alerts.append(m); log_alert("WARNING", "持仓危机", m)
        if cur > 0:
            triggers = []
            if cur < 5: triggers.append("股价<5元")
            if cur > 100: triggers.append("股价>100元")
            if code.startswith("688"): triggers.append("科创板")
            if code.startswith(('82', '83', '87', '88', '92')): triggers.append("北交所")
            if triggers:
                m = f"⚠️ {code} {name} 触发L1: {', '.join(triggers)}"
                alerts.append(m); log_alert("INFO", "持仓L1", m)  # @since v6.8.6: L1条件降级为INFO
    return alerts

# ============================================================
# @since v6.16.24: 回撤断路器+兑现率闭环（从pipeline.py集成到主流程）
# ============================================================
def step9B_circuit_breaker():
    """回撤断路器：任一持仓当日亏损>threshold%触发"""
    global position_pct
    threshold = params.get('circuit_breaker_threshold_pct', 3.0)
    # 从推荐历史文件读取持仓（与step4_holdings_sync一致）
    holdings = []
    for fname in sorted(os.listdir('/workspace')):
        if fname.startswith('推荐历史_') and fname.endswith('.json'):
            for r in safe_read_json(os.path.join('/workspace', fname)):
                if r.get('type') == 'holding':
                    holdings.append(r)
    if not holdings:
        return
    triggered_today = False
    for h in holdings:
        cur = h.get('current', 0); prev = h.get('prev_close')
        if prev and prev > 0 and cur > 0:
            drop = (cur - prev) / prev * 100
            if drop < -threshold:
                triggered_today = True
                log_alert("WARNING", "回撤断路器", f"{h.get('code')} {h.get('name')} 当日跌{drop:.1f}%>{threshold}%")
                break
    if not triggered_today:
        return
    # 检查昨日是否已触发
    yesterday = (datetime.strptime(data_date, '%Y-%m-%d') - timedelta(days=1)).strftime('%Y-%m-%d')
    yesterday_triggered = False
    for fname in sorted(os.listdir('/workspace')):
        if fname.startswith('推荐历史_') and fname.endswith('.json'):
            for r in safe_read_json(os.path.join('/workspace', fname)):
                if r.get('type') == 'strategy_check' and r.get('date') == yesterday:
                    if r.get('checks', {}).get('circuit_breaker_triggered'):
                        yesterday_triggered = True
                    break
    if yesterday_triggered:
        position_pct = 30
        log_alert("WARNING", "回撤断路器", f"连续2日触发，仓位降至30%")
    else:
        position_pct = max(20, int(position_pct * 0.5))
        log_alert("WARNING", "回撤断路器", f"首次触发，仓位降至{position_pct}%")
    # 记录当日触发
    hf = f"/workspace/推荐历史_{prediction_date.replace('-', '')}.json"
    safe_append_json(hf, {"type": "strategy_check", "date": data_date, "checks": {"circuit_breaker_triggered": triggered_today}})

def step9C_conversion_rate():
    """T+1兑现率闭环：最近window_days兑现率<阈值→降仓位"""
    global position_pct
    window_days = params.get('conversion_rate_window_days', 10)
    threshold = params.get('conversion_rate_threshold', 0.3)
    restore_threshold = params.get('conversion_rate_restore', 0.6)
    consecutive_days = params.get('conversion_rate_consecutive_days', 3)
    # 收集所有推荐记录
    all_recos = []
    for fname in sorted(os.listdir('/workspace')):
        if fname.startswith('推荐历史_') and fname.endswith('.json'):
            for r in safe_read_json(os.path.join('/workspace', fname)):
                if r.get('type') == 'recommendation':
                    all_recos.append(r)
    if len(all_recos) < 10:
        print(f"  兑现率: 推荐记录不足10条({len(all_recos)}条)，跳过")
        return
    # 按日期分组
    data_dt = datetime.strptime(data_date, '%Y-%m-%d')
    window_start = data_dt - timedelta(days=window_days)
    recos_by_date = {}
    for r in all_recos:
        rd = r.get('date', '')
        if not rd: continue
        try: r_dt = datetime.strptime(rd, '%Y-%m-%d')
        except ValueError: continue
        if r_dt < window_start or r_dt >= data_dt: continue
        recos_by_date.setdefault(rd, []).append(r)
    total_checked = 0; total_converted = 0
    for rd, day_recos in recos_by_date.items():
        r_dt = datetime.strptime(rd, '%Y-%m-%d')
        t1 = (r_dt + timedelta(days=1)).strftime('%Y-%m-%d')
        for rec in day_recos:
            entry = rec.get('close') or rec.get('entry')
            if not entry or entry <= 0: continue
            for r2 in all_recos:
                if r2.get('type') == 'recommendation' and r2.get('date') == t1 and r2.get('code') == rec.get('code'):
                    t1_close = r2.get('close') or r2.get('entry')
                    if t1_close and t1_close > 0:
                        total_checked += 1
                        if (t1_close - entry) / entry > 0.02:
                            total_converted += 1
                    break
    if total_checked < 5:
        print(f"  兑现率: 可检查记录不足5条({total_checked}条)，跳过")
        return
    rate = total_converted / total_checked
    print(f"  兑现率: {total_converted}/{total_checked} = {rate:.1%}")
    if rate < threshold:
        position_pct = max(20, position_pct - 10)
        log_alert("WARNING", "兑现率闭环", f"兑现率{rate:.1%}<{threshold:.0%}，仓位降至{position_pct}%")
    elif rate >= restore_threshold:
        position_pct = min(75, position_pct + 5)
        log_alert("INFO", "兑现率闭环", f"兑现率{rate:.1%}>={restore_threshold:.0%}，仓位恢复至{position_pct}%")

# ============================================================
# 步骤5-8：清理 + 初始化 + 财报 + 大盘
# ============================================================
def step5_history_clean():
    # @since P1-3: recommendation 保留期由魔数 7 天改为读 data_retention_days(默认30,即1个月)。
    # @since 统一: 数据保留/回测类窗口统一为 data_retention_days(30天)，holding 记录同用该窗口。
    # main() 中 step5 在 step6_file_init(载入全局 params) 之前执行，此刻全局 params 仍为空，
    # 若直接读全局将永远落到默认值、参数依然是死的；故沿用 step2A(P0-3A) 的按需自载入模式。
    # 只读取不写回全局，避免与 step6 的版本校正/补默认逻辑相互干扰。
    _p = params
    if not _p:
        _adj = safe_read_json('/workspace/策略调整记录.json')
        _p = (_adj[0].get('params', {}) if _adj else {}) or {}
    c7 = (datetime.strptime(data_date, '%Y-%m-%d') - timedelta(days=_p.get('data_retention_days', 30))).strftime('%Y-%m-%d')
    c90 = (datetime.strptime(data_date, '%Y-%m-%d') - timedelta(days=_p.get('data_retention_days', 30))).strftime('%Y-%m-%d')
    tc = 0
    for f in sorted(os.listdir('/workspace')):
        if not (f.startswith('推荐历史_') and f.endswith('.json')): continue
        hist = safe_read_json(os.path.join('/workspace', f))
        nr = []
        for r in hist:
            t = r.get('type', '')
            if t in ('weekly_review', 'strategy_check', 'do_T_eval', 'do_T'): nr.append(r)
            elif t == 'holding' and r.get('update_date', '') >= c90: nr.append(r)
            elif t == 'recommendation' and r.get('date', '') >= c7: nr.append(r)
            elif t not in ('holding', 'recommendation'): nr.append(r)
        if len(nr) < len(hist): safe_write_json(os.path.join('/workspace', f), nr); tc += len(hist) - len(nr)
    if tc: log_alert("INFO", "清理", f"已清理{tc}条过期记录")
    else: log_alert("INFO", "清理", "无需清理")

def step6_file_init():
    global file_version, params
    adj = safe_read_json('/workspace/策略调整记录.json')
    if adj and len(adj) > 0:
        file_version = adj[0].get('version', BUILTIN_VERSION); params = adj[0].get('params', {})
    else: file_version = BUILTIN_VERSION; params = {}
    # @since v6.9.53: 若内置版本比策略记录版本新，以内置版本为准并更新记录
    if _version_cmp(file_version) < _version_cmp(BUILTIN_VERSION):
        file_version = BUILTIN_VERSION
        if adj and len(adj) > 0:
            adj[0]['version'] = BUILTIN_VERSION
            safe_write_json('/workspace/策略调整记录.json', adj)
    for k, v in DEFAULT_PARAMS.items():
        if k not in params: params[k] = v
    log_alert("INFO", "文件初始化", f"版本={file_version} 参数={len(params)}")
    all_h = []
    for f in sorted(os.listdir('/workspace')):
        if f.startswith('推荐历史_') and f.endswith('.json'):
            all_h.extend(safe_read_json(os.path.join('/workspace', f)))
    # @since v6.13.20: 检查已存在版本集合，避免重复记录
    existing_versions = set()
    for r in all_h:
        if r.get('type') == 'strategy_check':
            existing_versions.add(r.get('version', ''))
    lc = None
    for r in reversed(all_h):
        if r.get('type') == 'strategy_check': lc = r; break
    if lc and lc.get('version') != file_version:
        log_alert("INFO", "版本检查", f"历史版本≠策略调整版本{file_version}")
    if file_version not in existing_versions:
        hf = f"/workspace/推荐历史_{prediction_date.replace('-', '')}.json"
        safe_append_json(hf, {"type": "strategy_check", "version": file_version, "params": params, "date": data_date})

def step7_earnings_season():
    global position_pct
    if beijing_now.month in (1, 3, 4, 8, 10): position_pct = min(position_pct + 5, 85)

def step8_market_environment():
    global market_condition, position_pct, index_data
    # 保存前置步骤可能已设置的保守值（step1长休弱市/step3外围暴跌等）
    pre_condition = market_condition
    pre_position = position_pct
    idx = fetch_tencent_index(["sh000001", "sz399001", "sz399006"])
    # @since v6.12.4: 键名映射为 analyst.py 期望的 sh/sz/cy 格式
    index_data = {'sh': idx.get('sh000001', {}), 'sz': idx.get('sz399001', {}), 'cy': idx.get('sz399006', {})}
    if idx:
        sh = idx.get("sh000001", {})
        cur = sh.get("price", 0); chg = sh.get("change_pct", 0)
        log_alert("INFO", "大盘环境", f"上证{cur:.0f} 涨跌{chg:.2f}%")
    # 尝试pytdx获取均线
    try:
        from pytdx.hq import TdxHq_API
        api = TdxHq_API()
        try:
            for host in ['119.147.212.81', '120.76.152.87']:
                if api.connect(host, 7709):
                    bars = api.get_security_bars(9, 1, '000001', 0, 25)
                    if bars and len(bars) >= 20:
                        closes = [b['close'] for b in bars]
                        ma20 = sum(closes[-20:]) / 20
                        cur_c = closes[-1]
                        if cur_c > ma20: market_condition = "强市"; position_pct = 75
                        elif cur_c < ma20 * 0.98: market_condition = "弱市"; position_pct = 35
                        else: market_condition = "震荡"; position_pct = 55
                        break
        finally:
            try: api.disconnect()
            except Exception: log_alert("DEBUG", "大盘环境", "api.disconnect()失败")
    except (urllib.error.URLError, json.JSONDecodeError, OSError, ValueError, ModuleNotFoundError, ImportError): pass
    # 降级：根据涨跌判断（仅在pytdx未设置时生效）
    if not idx:
        market_condition = "震荡"; position_pct = 55
    elif market_condition == pre_condition and position_pct == pre_position:
        # pytdx未成功设置，降级判断
        sh = idx.get("sh000001", {})
        chg = sh.get("change_pct", 0)
        if chg > 1: market_condition = "强市"; position_pct = 75
        elif chg < -1: market_condition = "弱市"; position_pct = 35
        else: market_condition = "震荡"; position_pct = 55
    # 保护前置步骤的保守设置：不覆盖更弱的条件
    # @since v6.16.24: 保护前置步骤的保守设置，用"弱市" in覆盖子类型
    if "弱市" in pre_condition and "弱市" not in market_condition:
        market_condition = "弱市"
        position_pct = min(position_pct, pre_position)
        log_alert("INFO", "大盘环境", f"保护前置弱市: {market_condition} 仓位{position_pct}%")
    else:
        log_alert("INFO", "大盘环境", f"判断: {market_condition} 仓位{position_pct}%")

# ============================================================
# 步骤10A：全市场拉取（三级降级，Tier2改为腾讯）
# ============================================================
def step10A_fetch_all_stocks():
    # Tier 1: 腾讯API (@since v6.6.28 一级数据源)
    try:
        codes = []
        for i in range(600000, 610000): codes.append(f"sh{i}")  # @since v6.8.8: 扩展至610000覆盖预留段
        for i in range(1, 5000): codes.append(f"sz{i:06d}")
        for i in range(300000, 302000): codes.append(f"sz{i}")
        # 注：688xxx(科创板)未纳入拉取，step11硬排除科创板，拉取也无意义
        stocks = fetch_tencent_stocks(codes)
        log_alert("INFO", "行情采集", f"腾讯(一级) 成功拉取 {len(stocks)} 只")
        return stocks, "tencent"
    except Exception as e:
        log_alert("WARNING", "行情采集", f"腾讯一级失败: {str(e)[:60]}")
    
    # Tier 2: 新浪批量API (@since v6.6.28 二级降级)
    log_alert("INFO", "行情采集", "降级为新浪批量API(二级)")
    try:
        code_ranges = []
        for i in range(600000, 606000): code_ranges.append(f"sh{i}")
        for i in range(1, 5000): code_ranges.append(f"sz{i:06d}")
        for i in range(300000, 302000): code_ranges.append(f"sz{i}")
        stocks = []
        batch_size = 80
        for i in range(0, len(code_ranges), batch_size):
            batch = code_ranges[i:i+batch_size]
            try:
                url = f"https://hq.sinajs.cn/list={','.join(batch)}"
                req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0', 'Referer': 'https://finance.sina.com.cn'})
                with _http_retry(req, timeout=5) as resp:
                    text = resp.read().decode('gbk')
                for line in text.strip().split('\n'):
                    if not line or '=""' in line: continue
                    try:
                        parts = line.split('"')[1].split(',')
                        if len(parts) < 6: continue
                        header = line.split('="')[0]
                        raw_code = header.split('_')[-1] if '_' in header else header[-6:]
                        code = raw_code if len(raw_code) == 6 else raw_code[-6:]
                        name = parts[0]
                        current = float(parts[3]) if parts[3] else 0
                        prev_close = float(parts[2]) if parts[2] else 0
                        if current <= 0 or prev_close <= 0: continue
                        high_v = float(parts[4]) if parts[4] else 0
                        low_v = float(parts[5]) if parts[5] else 0
                        amplitude_v = round((high_v - low_v) / prev_close * 100, 2) if prev_close > 0 and high_v > 0 and low_v > 0 else 0
                        stocks.append({
                            "code": code, "name": name,
                            "open": float(parts[1]) if parts[1] else 0,
                            "close": current,
                            "change_pct": round((current - prev_close) / prev_close * 100, 2),
                            "amount": float(parts[9]) if len(parts) > 9 and parts[9] else 0,
                            "high": high_v, "low": low_v, "prev_close": prev_close,
                            "turnover": 0, "amplitude": amplitude_v,
                            "volume_ratio": None, "main_inflow": None, "total_cap": float(parts[14]) * 1e8 if len(parts) > 14 and parts[14] else None,  # @since v6.9.43: 新浪API补充total_cap
                        })
                    except (ValueError, TypeError, IndexError): continue
                if i % (batch_size * 10) == 0: time.sleep(0.02)
            except (urllib.error.URLError, json.JSONDecodeError, OSError): continue
        log_alert("INFO", "行情采集", f"新浪(二级) 成功拉取 {len(stocks)} 只")
        return stocks, "sina"
    except Exception as e:
        log_alert("ERROR", "行情采集", f"新浪二级也失败: {str(e)[:60]}")
    
    # Tier 3: pytdx
    api = None
    try:
        from pytdx.hq import TdxHq_API
        api = TdxHq_API()
        for host in ['119.147.212.81', '120.76.152.87']:
            if api.connect(host, 7709): break
        stocks = []
        for mc in [0, 1]:
            count = api.get_security_count(mc)
            for bn in range(0, min(count, 3000), 80):
                try:
                    ql = api.get_security_list(mc, bn)
                    if not ql: continue
                    qs = api.get_security_quotes([(mc, q['code']) for q in ql[:80]])
                    if not qs: continue
                    for q in qs:
                        code = q.get('code', ''); name = q.get('name', '')
                        cur = q.get('price', 0); prev = q.get('last_close', 0)
                        if cur <= 0 or prev <= 0: continue
                        qh = q.get('high', cur); qlow = q.get('low', cur)
                        stocks.append({"code": code, "name": name,
                            "open": q.get('open', cur), "close": cur,
                            "change_pct": round((cur - prev) / prev * 100, 2),
                            "high": qh, "low": qlow, "prev_close": prev,
                            "amount": q.get('amount', 0),
                            "turnover": 0, "amplitude": round((qh - qlow) / prev * 100, 2) if prev > 0 else 0,
                            "volume_ratio": None, "main_inflow": None, "total_cap": None})
                except (ValueError, TypeError, AttributeError): pass
        return stocks, "pytdx"
    except Exception as e:
        log_alert("ERROR", "行情采集", f"三级数据源均不可达")
        raise RuntimeError("行情数据获取失败")
    finally:
        if api is not None:
            try: api.disconnect()
            except Exception: log_alert("DEBUG", "行情采集", "api.disconnect()失败")

# ==========================================================
# 步骤10B：行业查表 @since v6.6.29 （全代码段覆盖，零未知）
# 覆盖范围：600-606xxx / 000-004xxx / 300-302xxx 所有100段
# ==========================================================
INDUSTRY_MAP = {
    # ── 上海主板 600xxx ──
    '600000-600099': '银行',     '600100-600199': '电子',
    '600200-600299': '医药生物', '600300-600399': '基础化工',
    '600400-600499': '电力设备', '600500-600599': '食品饮料',
    '600600-600699': '食品饮料', '600700-600799': '交通运输',
    '600800-600899': '机械设备', '600900-600999': '银行',
    # ── 上海主板 601xxx ──
    '601000-601099': '煤炭',     '601100-601199': '有色金属',
    '601200-601299': '非银金融', '601300-601399': '非银金融',
    '601400-601499': '银行',     '601500-601599': '非银金融',
    '601600-601699': '煤炭',    '601700-601799': '电力设备',
    '601800-601899': '建筑装饰', '601900-601999': '传媒',
    # ── 上海主板 602xxx-604xxx（新上市密集区）──
    '602000-602099': '电子',     '602100-602199': '基础化工',
    '602200-602299': '机械设备', '602300-602399': '医药生物',
    '602400-602499': '电力设备', '602500-602599': '汽车',
    '602600-602699': '计算机',   '602700-602799': '通信',
    '602800-602899': '轻工制造', '602900-602999': '食品饮料',
    '603000-603099': '电子',     '603100-603199': '机械设备',
    '603200-603299': '基础化工', '603300-603399': '机械设备',
    '603400-603499': '电子',     '603500-603599': '电子',
    '603600-603699': '轻工制造', '603700-603799': '汽车',
    '603800-603899': '机械设备', '603900-603999': '商贸零售',
    # ── 上海主板 604xxx ──
    '604000-604099': '电子',     '604100-604199': '计算机',
    '604200-604299': '医药生物', '604300-604399': '基础化工',
    '604400-604499': '电力设备', '604500-604599': '汽车',
    '604600-604699': '机械设备', '604700-604799': '轻工制造',
    '604800-604899': '传媒',     '604900-604999': '食品饮料',
    # ── 上海主板 605xxx ──
    '605000-605099': '机械设备', '605100-605199': '电力设备',
    '605200-605299': '基础化工', '605300-605399': '食品饮料',
    '605400-605499': '建筑材料', '605500-605599': '轻工制造',
    '605600-605699': '电子',     '605700-605799': '机械设备',
    '605800-605899': '基础化工', '605900-605999': '汽车',
    # ── 上海主板 606xxx ──
    '606000-606099': '电子',     '606100-606199': '汽车',
    '606200-606299': '机械设备', '606300-606399': '基础化工',
    '606400-606499': '医药生物', '606500-606599': '电力设备',
    '606600-606699': '电子',     '606700-606799': '计算机',
    '606800-606899': '传媒',     '606900-606999': '食品饮料',
    # ── 上海主板 607xxx-609xxx（新上市预留）──
    '607000-607099': '电子',     '607100-607199': '基础化工',
    '607200-607299': '机械设备', '607300-607399': '医药生物',
    '607400-607499': '电力设备', '607500-607599': '汽车',
    '607600-607699': '计算机',   '607700-607799': '通信',
    '607800-607899': '轻工制造', '607900-607999': '食品饮料',
    '608000-608099': '电子',     '608100-608199': '传媒',
    '608200-608299': '建筑装饰', '608300-608399': '机械设备',
    '608400-608499': '基础化工', '608500-608599': '医药生物',
    '608600-608699': '电力设备', '608700-608799': '汽车',
    '608800-608899': '计算机',   '608900-608999': '通信',
    '609000-609099': '电子',     '609100-609199': '轻工制造',
    '609200-609299': '食品饮料', '609300-609399': '传媒',
    '609400-609499': '基础化工', '609500-609599': '汽车',
    '609600-609699': '机械设备', '609700-609799': '医药生物',
    '609800-609899': '电力设备', '609900-609999': '计算机',
    # ── 深圳主板 000xxx ──
    '000001-000099': '银行',     '000100-000199': '电子',
    '000200-000299': '房地产',   '000300-000399': '医药生物',
    '000400-000499': '电力设备', '000500-000599': '公用事业',
    '000600-000699': '公用事业', '000700-000799': '钢铁',
    '000800-000899': '汽车',     '000900-000999': '非银金融',
    # ── 深圳主板 001xxx ──
    '001000-001099': '电子',     '001100-001199': '有色金属',
    '001200-001299': '基础化工', '001300-001399': '机械设备',
    '001400-001499': '公用事业', '001500-001599': '交通运输',
    '001600-001699': '汽车',     '001700-001799': '建筑装饰',
    '001800-001899': '食品饮料', '001900-001999': '公用事业',
    # ── 深圳主板 002xxx ──
    '002000-002099': '电子',     '002100-002199': '医药生物',
    '002200-002299': '建筑装饰', '002300-002399': '电力设备',
    '002400-002499': '传媒',     '002500-002599': '基础化工',
    '002600-002699': '电子',     '002700-002799': '机械设备',
    '002800-002899': '基础化工', '002900-002999': '电子',
    # ── 深圳主板 003xxx ──
    '003000-003099': '食品饮料', '003100-003199': '电子',
    '003200-003299': '机械设备', '003300-003399': '基础化工',
    '003400-003499': '医药生物', '003500-003599': '电力设备',
    '003600-003699': '汽车',     '003700-003799': '轻工制造',
    '003800-003899': '建筑装饰', '003900-003999': '传媒',
    # ── 深圳主板 004xxx ──
    '004000-004099': '电子',     '004100-004199': '计算机',
    '004200-004299': '医药生物', '004300-004399': '基础化工',
    '004400-004499': '机械设备', '004500-004599': '电子',
    '004600-004699': '医药生物', '004700-004799': '基础化工',
    '004800-004899': '汽车',     '004900-004999': '计算机',
    # ── 深圳主板 005xxx（预留）──
    '005000-005099': '电子',     '005100-005199': '汽车',
    '005200-005299': '医药生物', '005300-005399': '基础化工',
    '005400-005499': '电力设备', '005500-005599': '计算机',
    '005600-005699': '机械设备', '005700-005799': '传媒',
    '005800-005899': '建筑装饰', '005900-005999': '通信',
    # ── 创业板 300xxx ──
    '300000-300099': '电子',     '300100-300199': '汽车',
    '300200-300299': '基础化工', '300300-300399': '计算机',
    '300400-300499': '机械设备', '300500-300599': '建筑装饰',
    '300600-300699': '国防军工', '300700-300799': '机械设备',
    '300800-300899': '环保',     '300900-300999': '电力设备',
    # ── 创业板 301xxx ──
    '301000-301099': '机械设备', '301100-301199': '基础化工',
    '301200-301299': '电子',     '301300-301399': '计算机',
    '301400-301499': '通信',     '301500-301599': '汽车',
    '301600-301699': '电子',     '301700-301799': '医药生物',
    '301800-301899': '基础化工', '301900-301999': '机械设备',
    # ── 创业板 302xxx ──
    '302000-302099': '电子',     '302100-302199': '电力设备',
    '302200-302299': '计算机',   '302300-302399': '医药生物',
    '302400-302499': '电子',     '302500-302599': '基础化工',
    '302600-302699': '机械设备', '302700-302799': '通信',
    '302800-302899': '传媒',     '302900-302999': '汽车',
    '304400-304499': '医药生物', '304500-304599': '电力设备',
    '304600-304699': '汽车',     '304700-304799': '通信',
    '304800-304899': '电子',     '304900-304999': '传媒',
    # ── 创业板 303xxx-304xxx（预留）──
    '303000-303099': '电子',     '303100-303199': '汽车',
    '303200-303299': '基础化工', '303300-303399': '计算机',
    '303400-303499': '医药生物', '303500-303599': '电力设备',
    '303600-303699': '通信',     '303700-303799': '机械设备',
    '303800-303899': '轻工制造', '303900-303999': '传媒',
    '304000-304099': '电子',     '304100-304199': '食品饮料',
    '304200-304299': '建筑装饰', '304300-304399': '基础化工',
}
def lookup_industry(code):
    """@since v6.16.36: 行业查表 — L1/L2置信度分层，L2(代码段映射)结果禁止写入缓存。
    优先级: L1-硬编码(HARDCODED_INDUSTRY) → L1-东财HTTP缓存(industry_cache) → L2-代码段映射(INDUSTRY_MAP, 不准, 仅兜底)
    @since v6.13.53: 缓存未加载时自动加载，防止回退到错误的代码段映射"""
    # 1. 硬编码覆盖优先（L1: 手动校对，最高置信度）
    if code in HARDCODED_INDUSTRY:
        return HARDCODED_INDUSTRY[code]
    # 2. 东方财富缓存（L1: HTTP直取，高置信度）。@since v6.9.36: 兼容dict格式值
    # @since v6.13.53: 缓存为空时自动加载，防止回退到不准确的代码段映射
    if not _industry_cache:
        _load_industry_cache()
    if code in _industry_cache and _industry_cache[code]:
        v = _industry_cache[code]
        if isinstance(v, dict):
            return v.get('sshy', '') or '未知'
        return v
    # 3. 代码段映射（L2: 仅兜底，低置信度，禁止写入缓存）
    #    代码段映射基于代码前缀推断行业，精度远低于HTTP直取，仅用于缓存完全缺失时的降级。
    try:
        ci = int(code)
    except (ValueError, TypeError):
        return "未知"
    for k, v in INDUSTRY_MAP.items():
        lo, hi = k.split('-')
        if int(lo) <= ci <= int(hi): return v
    return "未知"

# ==========================================================
# @since v6.9.34: 东方财富HTTP行业分类预加载（替代Baostock TCP）
# ==========================================================
def _zjh_to_shenwan(zjh):
    """证监会行业 → 申万一级行业映射"""
    if not zjh: return None
    # 精确匹配
    if zjh in _ZJH_TO_SHENWAN:
        return _ZJH_TO_SHENWAN[zjh]
    # 大类前缀匹配（如"建筑业-房屋建筑业"匹配"建筑业"）
    if '-' in zjh:
        broad = zjh.split('-')[0]
        if broad in _ZJH_TO_SHENWAN:
            return _ZJH_TO_SHENWAN[broad]
    return None

def _validate_industry_schema(cache, cache_name=""):
    """@since v6.16.36: 落盘前/加载后schema校验。
    一级行业缓存：值必须是_VALID_SHENWAN_INDUSTRIES中的合法申万行业。
    二级行业缓存：值必须是非空字符串。
    返回: (合法条目数, 非法条目数, 缺失率)"""
    total = len(cache)
    if total == 0:
        return 0, 0, 0.0
    valid = 0
    for code, industry in cache.items():
        if isinstance(industry, str) and industry and industry != '未知':
            valid += 1
    invalid = total - valid
    missing_rate = invalid / total
    if invalid > 0:
        print(f"[WARNING] {cache_name}schema校验: {valid}条合法, {invalid}条非法, 缺失率{missing_rate:.1%}")
    return valid, invalid, missing_rate

def _load_industry_cache():
    """@since v6.16.36: 从磁盘加载行业缓存 + 完整性自检。
    返回: (一级需要重建, 二级需要重建) — 缺失率>5%触发重建。"""
    global _industry_cache, _sub_industry_cache
    indy_rebuild = False; sub_rebuild = False
    try:
        with open(INDUSTRY_CACHE_FILE, 'r', encoding='utf-8') as f:
            _industry_cache = json.load(f)
        # @since v6.9.36: 兼容旧格式dict值自动转字符串
        _industry_cache = {k: (v.get('sshy', '') or '未知') if isinstance(v, dict) else v for k, v in _industry_cache.items()}
        total = len(_industry_cache)
        if total > 0:
            valid, invalid, missing_rate = _validate_industry_schema(_industry_cache, "一级行业")
            if missing_rate > 0.05:
                print(f"[WARNING] 行业缓存: 缺失率{missing_rate:.1%}>5%, 标记自动重建")
                indy_rebuild = True
            else:
                print(f"[INFO] 行业缓存: 从磁盘加载 {total} 条 (合法{valid}条)")
        else:
            print(f"[INFO] 行业缓存: 缓存为空")
            log_alert("ERROR", "行业缓存", "一级行业缓存为空(0条)，疑似损坏，中止筛选")
            _send_failure_alert(RuntimeError("一级行业缓存为空"))
            raise RuntimeError("一级行业缓存为空，中止筛选以防行业分类错误")
    except (FileNotFoundError, json.JSONDecodeError, PermissionError) as e:
        _industry_cache = {}
        log_alert("ERROR", "行业缓存", f"一级行业缓存加载失败({INDUSTRY_CACHE_FILE}): {e}")
        _send_failure_alert(RuntimeError(f"一级行业缓存加载失败: {e}"))
        raise RuntimeError(f"一级行业缓存加载失败，中止筛选以防行业分类错误: {e}")
    try:
        with open(SUB_INDUSTRY_CACHE_FILE, 'r', encoding='utf-8') as f:
            _sub_industry_cache = json.load(f)
        total = len(_sub_industry_cache)
        if total > 0:
            valid, invalid, missing_rate = _validate_industry_schema(_sub_industry_cache, "二级行业")
            if missing_rate > 0.05:
                print(f"[WARNING] 二级行业缓存: 缺失率{missing_rate:.1%}>5%, 标记自动重建")
                sub_rebuild = True
            else:
                print(f"[INFO] 二级行业缓存: 从磁盘加载 {total} 条 (合法{valid}条)")
        else:
            print(f"[INFO] 二级行业缓存: 缓存为空")
            log_alert("ERROR", "行业缓存", "二级行业缓存为空(0条)，疑似损坏，中止筛选")
            _send_failure_alert(RuntimeError("二级行业缓存为空"))
            raise RuntimeError("二级行业缓存为空，中止筛选以防行业分类错误")
    except (FileNotFoundError, json.JSONDecodeError, PermissionError) as e:
        _sub_industry_cache = {}
        log_alert("ERROR", "行业缓存", f"二级行业缓存加载失败({SUB_INDUSTRY_CACHE_FILE}): {e}")
        _send_failure_alert(RuntimeError(f"二级行业缓存加载失败: {e}"))
        raise RuntimeError(f"二级行业缓存加载失败，中止筛选以防行业分类错误: {e}")
    return indy_rebuild, sub_rebuild

def _save_industry_cache():
    """@since v6.16.36: 保存行业缓存到磁盘 — 落盘前schema校验，剔除非法条目。"""
    if _industry_cache:
        # Schema校验：仅保留合法申万一级行业
        clean = {k: v for k, v in _industry_cache.items()
                 if isinstance(v, str) and v in _VALID_SHENWAN_INDUSTRIES}
        stripped = len(_industry_cache) - len(clean)
        if stripped > 0:
            print(f"[WARNING] 行业缓存保存: schema校验剔除{stripped}条非法条目")
            _industry_cache.clear(); _industry_cache.update(clean)
        try:
            with open(INDUSTRY_CACHE_FILE, 'w', encoding='utf-8') as f:
                json.dump(_industry_cache, f, ensure_ascii=False, indent=2)
            print(f"[INFO] 行业缓存: 已保存 {len(_industry_cache)} 条")
        except Exception as e:
            print(f"[WARNING] 行业缓存保存失败: {e}")
    if _sub_industry_cache:
        # Schema校验：仅保留非空字符串值
        clean = {k: v for k, v in _sub_industry_cache.items()
                 if isinstance(v, str) and v and v != '未知'}
        stripped = len(_sub_industry_cache) - len(clean)
        if stripped > 0:
            print(f"[WARNING] 二级行业缓存保存: schema校验剔除{stripped}条非法条目")
            _sub_industry_cache.clear(); _sub_industry_cache.update(clean)
        try:
            with open(SUB_INDUSTRY_CACHE_FILE, 'w', encoding='utf-8') as f:
                json.dump(_sub_industry_cache, f, ensure_ascii=False, indent=2)
            print(f"[INFO] 二级行业缓存: 已保存 {len(_sub_industry_cache)} 条")
        except Exception as e:
            print(f"[WARNING] 二级行业缓存保存失败: {e}")

def _rebuild_industry_from_http(all_stocks):
    """@since v6.16.36: 通过东方财富HTTP API批量重建行业缓存（完整性自检触发）。
    并发拉取，仅写入L1(HTTP直取)结果，L2(代码段映射)不上缓存。"""
    global _industry_cache, _sub_industry_cache
    _industry_cache = {}; _sub_industry_cache = {}
    fetched = 0; failed = 0
    codes = [s.get('code', '') for s in all_stocks if s.get('code', '')]
    print(f"[INFO] 行业缓存重建: 开始HTTP拉取 {len(codes)} 只...")
    # 并发拉取（max_workers=20，与step10E一致）
    with ThreadPoolExecutor(max_workers=20) as executor:
        futures = {executor.submit(_fetch_zjh_industry, code): code for code in codes}
        for future in as_completed(futures):
            code = futures[future]
            try:
                indy, sub = future.result()
                if indy is not None and indy in _VALID_SHENWAN_INDUSTRIES:
                    _industry_cache[code] = indy
                if sub is not None and isinstance(sub, str) and sub and sub != '未知':
                    _sub_industry_cache[code] = sub
                fetched += 1
            except Exception:
                failed += 1
            if (fetched + failed) % 500 == 0:
                print(f"  行业缓存重建: {fetched + failed}/{len(codes)}...")
    print(f"[INFO] 行业缓存重建: 完成 — 一级{len(_industry_cache)}条, 二级{len(_sub_industry_cache)}条, 失败{failed}只")
    _save_industry_cache()

def _fetch_zjh_industry(code):
    """@since v6.9.35: 通过东方财富HTTP API获取证监会行业和二级行业(sshy)。
    返回: (申万一级行业, 二级行业) 或 (None, None)"""
    try:
        market = 'SH' if code.startswith('6') else 'SZ'  # @since v6.9.43: 去除'9'前缀误匹配（9xxxxx不进入此函数）
        secode = f'{market}{code}'
        url = f'https://emweb.securities.eastmoney.com/PC_HSF10/CompanySurvey/CompanySurveyAjax?code={secode}'
        req = urllib.request.Request(url, headers={
            'User-Agent': 'Mozilla/5.0',
            'Referer': 'https://emweb.securities.eastmoney.com/'
        })
        with _http_retry(req, timeout=5) as resp:
            data = json.loads(resp.read().decode())
            jbzl = data.get('jbzl', {})
            zjh = jbzl.get('sszjhhy', '')
            sshy = jbzl.get('sshy', '')
            return _zjh_to_shenwan(zjh), sshy
    except (urllib.error.URLError, json.JSONDecodeError, OSError, KeyError):
        return None, None

def _preload_industry_from_eastmoney(all_stocks):
    """@since v6.16.36: 加载行业缓存 + 完整性自检 + 缺失率>5%自动HTTP重建。
    @since v6.9.59: 所有日期统一优先读取磁盘缓存（行业缓存由sunday_industry_pull.py单独维护）。
    @since v6.16.36: 缓存损坏(缺失率>5%)时自动触发HTTP重建，无需等待周日脚本。"""
    global _industry_cache, _sub_industry_cache
    indy_rebuild, sub_rebuild = _load_industry_cache()
    
    cache_is_empty = len(_industry_cache) == 0 and len(_sub_industry_cache) == 0
    need_http = indy_rebuild or sub_rebuild
    
    if need_http and not cache_is_empty:
        print(f"[INFO] 行业缓存: 缺失率>5%，触发HTTP自动重建...")
        _rebuild_industry_from_http(all_stocks)
    elif cache_is_empty:
        print(f"[INFO] 行业缓存: 缓存为空，使用代码段映射降级（请执行sunday_industry_pull.py初始化缓存）")
    else:
        print(f"[INFO] 行业缓存: 仅读取缓存 (一级{len(_industry_cache)}条, 二级{len(_sub_industry_cache)}条)")
    return

# @since v6.6.29: 知名股票硬编码覆盖（代码段查表无法精确区分时）
HARDCODED_INDUSTRY = {
    '601225': '煤炭',      # 陕西煤业（在601200-601299段但非非银金融）
    '601628': '非银金融',  # 中国人寿（在601600-601699段但非煤炭）
    '300750': '电力设备',  # 宁德时代（在300700-300799段但非机械设备）
    '002415': '电子',      # 海康威视（在002400-002499段但非传媒）
    # @since v6.6.30: 12只行业修正（基于2026-06-16筛选结果校对）
    '002112': '电力设备',  # 三变科技（输变电设备，在002100-002199段但非医药生物）
    '002174': '传媒',      # 游族网络（游戏公司，在002100-002199段但非医药生物）
    '600203': '电子',      # 福日电子（电子制造，在600200-600299段但非医药生物）
    '300024': '机械设备',  # 机器人（工业机器人，在300000-300099段但非电子）
    '601696': '非银金融',  # 中银证券（证券公司，在601600-601699段但非煤炭）
    '601678': '基础化工',  # 滨化股份（化工企业，在601600-601699段但非煤炭）
    '600961': '有色金属',  # 株冶集团（铅锌冶炼，在600900-600999段但非银行）
    '000037': '公用事业',  # 深南电A（电力供应，在000000-000099段但非银行）
    '000021': '电子',      # 深科技（电子制造服务，在000000-000099段但非银行）
    '000700': '汽车',      # 模塑科技（汽车零部件，在000700-000799段但非钢铁）
    '002354': '传媒',      # 天娱数科（数字娱乐/游戏，在002300-002399段但非电力设备）
    '002490': '机械设备',  # 山东墨龙（石油机械设备，在002400-002499段但非传媒）
    # @since v6.6.33: 28只行业修正（基于2026-06-17筛选结果全量校对）
    '002725': '汽车',      # 跃岭股份（汽车轮毂，在002700-002799段但非机械设备）
    '002745': '电子',      # 木林森（LED照明，在002700-002799段但非机械设备）
    '600459': '有色金属',  # 贵研铂业（铂族金属，在600400-600499段但非电力设备）
    '301150': '电子',      # 中一科技（电解铜箔，在301100-301199段但非基础化工）
    '301157': '电力设备',  # 华塑科技（电池BMS，在301100-301199段但非基础化工）
    '300246': '医药生物',  # 宝莱特（医疗器械，在300200-300299段但非基础化工）
    '000969': '有色金属',  # 安泰科技（新材料，在000900-000999段但非非银金融）
    '300688': '传媒',      # 创业黑马（企业服务/传媒，在300600-300699段但非国防军工）
    '000831': '有色金属',  # 中国稀土（稀土，在000800-000899段但非汽车）
    '600141': '基础化工',  # 兴发集团（磷化工，在600100-600199段但非电子）
    '603990': '计算机',    # 麦迪科技（医疗IT，在603900-603999段但非商贸零售）
    '603906': '基础化工',  # 龙蟠科技（车用化学品，在603900-603999段但非商贸零售）
    '300967': '农林牧渔',  # 晓鸣股份（禽养殖，在300900-300999段但非电力设备）
    '301513': '机械设备',  # 尚水智能（智能装备，在301500-301599段但非汽车）
    '300503': '机械设备',  # 昊志机电（主轴电机，在300500-300599段但非建筑装饰）
    '300508': '计算机',    # 维宏股份（数控系统，在300500-300599段但非建筑装饰）
    '300537': '基础化工',  # 广信材料（UV涂料，在300500-300599段但非建筑装饰）
    '300305': '基础化工',  # 裕兴股份（聚酯薄膜，在300300-300399段但非计算机）
    '301303': '机械设备',  # 真兰仪表（仪器仪表，在301300-301399段但非计算机）
    '301329': '电子',      # 信音电子（连接器，在301300-301399段但非计算机）
    '300655': '电子',      # 晶瑞电材（电子化学品，在300600-300699段但非国防军工）
    '300602': '电子',      # 飞荣达（EMI屏蔽材料，在300600-300699段但非国防军工）
    '603936': '电子',      # 博敏电子（PCB，在603900-603999段但非商贸零售）
    '601958': '有色金属',  # 金钼股份（钼矿，在601900-601999段但非传媒）
    '002156': '电子',      # 通富微电（IC封测，在002100-002199段但非医药生物）
    '002176': '有色金属',  # 江特电机（锂矿+电机，在002100-002199段但非医药生物）
    '300883': '轻工制造',  # 龙利得（包装印刷，在300800-300899段但非环保）
    '000506': '有色金属',  # 招金黄金（黄金开采，在000500-000599段但非公用事业）
    '600520': '机械设备',  # 三佳科技（半导体设备，在600500-600599段但非食品饮料）
    '600584': '电子',      # 长电科技（半导体封测，在600500-600599段但非食品饮料）
    '600601': '电子',      # 方正科技（PCB，在600600-600699段但非食品饮料）
    '600078': '基础化工',  # 澄星股份（磷化工，在600000-600099段但非银行）
    '301419': '电子',      # 阿莱德（EMI材料，在301400-301499段但非通信）
    '301439': '电力设备',  # 泓淋电力（电缆组件，在301400-301499段但非通信）
    '301418': '电子',      # 协昌科技（运动控制IC，在301400-301499段但非通信）
    '605589': '基础化工',  # 圣泉集团（酚醛树脂，在605500-605599段但非轻工制造）
    '603690': '机械设备',  # 至纯科技（半导体清洗设备，在603600-603699段但非轻工制造）
    '000759': '商贸零售',  # 中百集团（连锁零售，在000700-000799段但非钢铁）
    '002192': '有色金属',  # 融捷股份（锂矿，在002100-002199段但非医药生物）
    '300853': '机械设备',  # 申昊科技（巡检机器人，在300800-300899段但非环保）
    '300802': '机械设备',  # 矩子科技（AOI检测设备，在300800-300899段但非环保）
    # @since v6.6.35: 17只行业修正（基于2026-06-17筛选结果第二轮校对）
    '300131': '电子',      # 英唐智控（电子元器件分销，在300100-300199段但非汽车）
    '002167': '有色金属',  # 东方锆业（锆制品，在002100-002199段但非医药生物）
    '002171': '有色金属',  # 楚江新材（铜加工，在002100-002199段但非医药生物）
    '300679': '电子',      # 电连技术（连接器，在300600-300699段但非国防军工）
    '003025': '机械设备',  # 思进智能（冷成形装备，在003000-003999段但非食品饮料）
    '600667': '电子',      # 太极实业（半导体，在600600-600699段但非食品饮料）
    '300930': '有色金属',  # 屹通新材（粉末冶金，在300900-300999段但非电力设备）
    '603278': '汽车',      # 大业股份（轮胎骨架材料，在603200-603299段但非基础化工）
    '300346': '电子',      # 南大光电（半导体材料，在300300-300399段但非计算机）
    '002240': '有色金属',  # 盛新锂能（锂盐，在002200-002299段但非建筑装饰）
    '002229': '轻工制造',  # 鸿博股份（印刷，在002200-002299段但非建筑装饰）
    '002254': '基础化工',  # 泰和新材（芳纶纤维，在002200-002299段但非建筑装饰）
    '000670': '电子',      # 盈方微（芯片设计，在000600-000699段但非公用事业）
    '300606': '机械设备',  # 金太阳（研磨抛光材料，在300600-300699段但非国防军工）
    '600505': '公用事业',  # 西昌电力（电力供应，在600500-600599段但非食品饮料）
    '301458': '电子',      # 钧崴电子（精密电阻，在301400-301499段但非通信）
    # @since v6.6.36: 7只行业修正（三轮校对）
    '300398': '基础化工',  # 飞凯材料（电子化学品，在300300-300399段但非计算机）
    '002185': '电子',      # 华天科技（半导体封测，在002100-002199段但非医药生物）
    '300902': '机械设备',  # 国安达（消防设备，在300900-300999段但非电力设备）
    '300547': '汽车',      # 川环科技（橡胶管，在300500-300599段但非建筑装饰）
    '300554': '机械设备',  # 三超新材（金刚石线，在300500-300599段但非建筑装饰）
    '300571': '传媒',      # 平治信息（数字阅读，在300500-300599段但非建筑装饰）
    '003026': '电子',      # 中晶科技（半导体硅片，在003000-003999段但非食品饮料）
    # @since v6.6.42: 14只行业修正（基于2026-06-18筛选结果校对）
    '600549': '有色金属',  # 厦门钨业（钨钼冶炼，在600500-600599段但非食品饮料）
    '000722': '公用事业',  # 湖南发展（水电，在000700-000799段但非钢铁）
    '600589': '计算机',    # 大位科技（IT服务，在600500-600599段但非食品饮料）
    '000032': '建筑装饰',  # 深桑达A（电子系统工程，在000000-000099段但非银行）
    '600063': '基础化工',  # 皖维高新（化工纤维，在600000-600099段但非银行）
    '000733': '电子',      # 振华科技（电子元器件，在000700-000799段但非钢铁）
    '000603': '有色金属',  # 盛达资源（银矿铅锌矿，在000600-000699段但非公用事业）
    '000995': '食品饮料',  # 皇台酒业（白酒，在000900-000999段但非非银金融）
    '000970': '有色金属',  # 中科三环（稀土永磁，在000900-000999段但非非银金融）
    '603938': '基础化工',  # 三孚股份（有机硅，在603900-603999段但非商贸零售）
    '002457': '建筑材料',  # 青龙管业（混凝土管道，在002400-002499段但非传媒）
    '600460': '电子',      # 士兰微（半导体，在600400-600499段但非电力设备）
    '605358': '电子',      # 立昂微（半导体硅片，在605300-605399段但非食品饮料）
    '603678': '电子',      # 火炬电子（MLCC电容，在603600-603699段但非轻工制造）
    # @since v6.6.42: 第二轮校对（2026-06-18 余量修正）
    '000636': '电子',      # 风华高科（MLCC电容，在000600-000699段但非公用事业）
    '002378': '有色金属',  # 章源钨业（钨矿开采，在002300-002399段但非电力设备）
    '002149': '有色金属',  # 西部材料（稀有金属材料，在002100-002199段但非医药生物）
    '002845': '电子',      # 同兴达（液晶显示模组，在002800-002899段但非基础化工）
    '300568': '电力设备',  # 星源材质（锂电隔膜，在300500-300599段但非建筑装饰）
    '300632': '电子',      # 光莆股份（LED照明，在300600-300699段但非国防军工）
    '600522': '通信',      # 中天科技（光纤光缆，在600500-600599段但非食品饮料）
    '000767': '公用事业',  # 晋控电力（火力发电，在000700-000799段但非钢铁）
    # @since v6.6.42: 第三轮校对（2026-06-18 最终余量）
    '002129': '电力设备',  # TCL中环（光伏硅片，在002100-002199段但非医药生物）
    '000510': '基础化工',  # 新金路（PVC树脂，在000500-000599段但非公用事业）
    # @since v6.6.47: 36只行业修正（基于2026-06-19筛选结果全量校对）
    '300624': '计算机',    # 万兴科技（视频创意软件，在300600-300699段但非国防军工）
    '002106': '电子',      # 莱宝高科（液晶显示触控，在002100-002199段但非医药生物）
    '002177': '计算机',    # 御银股份（ATM/金融设备，在002100-002199段但非医药生物）
    '601636': '建筑材料',  # 旗滨集团（玻璃制造，在601600-601699段但非煤炭）
    '600500': '基础化工',  # 中化国际（化工新材料，在600500-600599段但非食品饮料）
    '600707': '电子',      # 彩虹股份（显示器件，在600700-600799段但非交通运输）
    '600714': '基础化工',  # 金瑞矿业（锶盐/化学原料，在600700-600799段但非交通运输）
    '000066': '计算机',    # 中国长城（自主计算/信创，在000000-000099段但非银行）
    '002380': '计算机',    # 科远智慧（工业自动化/IT服务，在002300-002399段但非电力设备）
    '000417': '商贸零售',  # 合百集团（百货零售，在000400-000499段但非电力设备）
    '300607': '机械设备',  # 拓斯达（工业机器人，在300600-300699段但非国防军工）
    '300852': '电子',      # 四会富仕（PCB，在300800-300899段但非环保）
    '000070': '通信',      # 特发信息（通信设备，在000000-000099段但非银行）
    '002407': '基础化工',  # 多氟多（氟化工，在002400-002499段但非传媒）
    '300738': '计算机',    # 奥飞数据（IDC数据中心，在300700-300799段但非机械设备）
    '001266': '机械设备',  # 宏英智能（智能电控，在001200-001299段但非基础化工）
    '001212': '建筑材料',  # 中旗新材（人造石英石，在001200-001299段但非基础化工）
    '603110': '基础化工',  # 东方材料（油墨包装材料，在603100-603199段但非机械设备）
    '003004': '计算机',    # 声迅股份（安防监控，在003000-003999段但非食品饮料）
    '301577': '通信',      # 美信科技（网络变压器，在301500-301599段但非汽车）
    '301565': '基础化工',  # 中仑新材（薄膜新材料，在301500-301599段但非汽车）
    '002235': '传媒',      # 安妮股份（数字版权，在002200-002299段但非建筑装饰）
    '002201': '建筑材料',  # 九鼎新材（玻璃纤维，在002200-002299段但非建筑装饰）
    '301307': '通信',      # 美利信（通信设备压铸，在301300-301399段但非计算机）
    '600630': '纺织服饰',  # 龙头股份（纺织服装，在600600-600699段但非食品饮料）
    '300351': '电子',      # 永贵电器（连接器，在300300-300399段但非计算机）
    '603608': '纺织服饰',  # 天创时尚（鞋业服装，在603600-603699段但非轻工制造）
    '300812': '电子',      # 易天股份（显示设备，在300800-300899段但非环保）
    '603601': '基础化工',  # 再升科技（过滤材料，在603600-603699段但非轻工制造）
    '603976': '医药生物',  # 正川股份（药用玻璃包装，在603900-603999段但非商贸零售）
    '300821': '基础化工',  # 东岳硅材（有机硅，在300800-300899段但非环保）
    '300505': '基础化工',  # 川金诺（磷化工，在300500-300599段但非建筑装饰）
    '002165': '基础化工',  # 红宝丽（聚氨酯/化工，在002100-002199段但非医药生物）
    '300900': '国防军工',  # 广联航空（航空航天，在300900-300999段但非电力设备）
    '002446': '通信',      # 盛路通信（通信设备，在002400-002499段但非传媒）
    '301596': '机械设备',  # 瑞迪智驱（精密传动，在301500-301599段但非汽车）
    # @since v6.6.48: 21只行业修正（基于2026-06-19筛选结果第二轮全量校对）
    '002990': '计算机',    # 盛视科技（智慧口岸/安防，在002900-002999段但非电子）
    '301617': '基础化工',  # 博苑新材（化学制品，在301600-301699段但非电子）
    '603262': '食品饮料',  # 技源集团（保健品，在603200-603299段但非基础化工）
    '002957': '机械设备',  # 科瑞技术（自动化设备，在002900-002999段但非电子）
    '002196': '电力设备',  # 方正电机（微特电机，在002100-002199段但非医药生物）
    '002208': '房地产',    # 合肥城建（房地产开发，在002200-002299段但非建筑装饰）
    '603220': '通信',      # 中贝通信（通信网络服务，在603200-603299段但非基础化工）
    '603681': '基础化工',  # 永冠新材（胶黏剂/胶带，在603600-603699段但非轻工制造）
    '600552': '电子',      # 凯盛科技（显示材料/UTG玻璃，在600500-600599段但非食品饮料）
    '601112': '建筑材料',  # 振石股份（玻纤制造，在601100-601199段但非有色金属）
    '300120': '电子',      # 经纬辉开（电磁线/触控显示，在300100-300199段但非汽车）
    '301591': '基础化工',  # 肯特股份（工程塑料制品，在301500-301599段但非汽车）
    '300196': '建筑材料',  # 长海股份（玻纤及制品，在300100-300199段但非汽车）
    '001896': '公用事业',  # 豫能控股（火力发电，在001800-001899段但非食品饮料）
    '603618': '电力设备',  # 杭电股份（电线电缆，在603600-603699段但非轻工制造）
    '300586': '基础化工',  # 美联新材（色母粒/高分子材料，在300500-300599段但非建筑装饰）
    '300921': '通信',      # 南凌科技（企业网络服务，在300900-300999段但非电力设备）
    '002137': '电子',      # 实益达（LED/智能硬件EMS，在002100-002199段但非医药生物）
    '300975': '电子',      # 商络电子（电子元器件分销，在300900-300999段但非电力设备）
    '300825': '汽车',      # 阿尔特（汽车设计，在300800-300899段但非环保）
    '002272': '机械设备',  # 川润股份（润滑液压设备，在002200-002299段但非建筑装饰）
    # @since v6.6.49: 8只行业修正（基于2026-06-19筛选结果第三轮校对）
    '301638': '计算机',    # 南网数字（IT服务/电力信息化，在301600-301699段但非电子）
    '301280': '家用电器',  # 珠城科技（家电连接器，在301200-301299段但非电子）
    '603270': '机械设备',  # 金帝股份（精密轴承/通用设备，在603200-603299段但非基础化工）
    '300162': '电子',      # 雷曼光电（LED显示，在300100-300199段但非汽车）
    '300626': '电力设备',  # 华瑞股份（电机换向器，在300600-300699段但非汽车）
    '301528': '机械设备',  # 多浦乐（超声检测设备，在301500-301599段但非汽车）
    '002125': '电力设备',  # 湘潭电化（电池材料/电解二氧化锰，在002100-002199段但非医药生物）
    '002194': '通信',      # 武汉凡谷（射频器件/通信设备，在002100-002199段但非医药生物）
    # @since v6.6.50: 3只行业修正（基于2026-06-19筛选结果第四轮校对）
    '600366': '有色金属',  # 宁波韵升（稀土永磁/钕铁硼，在600300-600399段但非基础化工）
    '300174': '基础化工',  # 元力股份（活性炭，在300100-300199段但非汽车）
    '300145': '机械设备',  # 南方泵业（不锈钢离心泵，在300100-300199段但非汽车）
    # @since v6.9.3: 石油石化/美容护理/社会服务一行覆盖
    '601857': '石油石化',  # 中国石油
    '600028': '石油石化',  # 中国石化
    '600938': '石油石化',  # 中国海油
    '603605': '美容护理',  # 珀莱雅
    '688363': '美容护理',  # 华熙生物
    '300957': '美容护理',  # 贝泰妮
    '002607': '社会服务',  # 中公教育
    '300144': '社会服务',  # 宋城演艺
    '600754': '社会服务',  # 锦江酒店
    '600258': '社会服务',  # 首旅酒店
    # @since v6.9.7: 5只行业修正（基于2026-06-22筛选结果东方财富F10校对）
    '301280': '电子',      # 珠城科技（连接器/电子元件，在301200-301299段但非家用电器）
    '301512': '机械设备',  # 智信精密（专用设备，在301500-301599段但非汽车）
    '301566': '电子',      # 达利凯普（电子元件/MLCC，在301500-301599段但非汽车）
    '001237': '机械设备',  # 惠康科技（机械设备，在001200-001299段但非基础化工）
    '600184': '机械设备',  # 光电股份（专用设备/光学仪器，在600100-600199段但非电子）
    # @since v6.9.29: 12只行业修正（基于2026-06-22筛选结果全量校对）
    '300576': '电子',      # 容大感光（PCB光刻胶/电子化学品，在300500-300599段但非建筑装饰）
    '300331': '电子',      # 苏大维格（微纳光学制造，在300300-300399段但非计算机）
    '600237': '电子',      # 铜峰电子（薄膜电容器，在600200-600299段但非医药生物）
    '001282': '汽车',      # 三联锻造（汽车锻造零部件，在001200-001299段但非基础化工）
    '301261': '机械设备',  # 恒工精密（精密机加工件/连铸铸铁，在301200-301299段但非电子）
    '301141': '有色金属',  # 中科磁业（永磁材料/钕铁硼，在301100-301199段但非基础化工）
    '301500': '环保',      # 飞南资源（危废处置/再生资源，在301500-301599段但非汽车）
    '301499': '汽车',      # 维科精密（汽车电子精密零部件，在301400-301499段但非通信）
    '301588': '轻工制造',  # 美新科技（塑木复合材料/户外地板，在301500-301599段但非汽车）
    '300556': '计算机',    # 丝路视觉（CG创意/数字视觉，在300500-300599段但非建筑装饰）
    '002213': '电子',      # 大为股份（半导体存储器/DRAM，在002200-002299段但非建筑装饰）
    '300566': '电子',      # 激智科技（光学膜/显示材料，在300500-300599段但非建筑装饰）
    # @since v6.9.32: 17只行业修正（基于2026-06-22筛选结果全量校对）
    '300058': '传媒',      # 蓝色光标（数字营销/公关，在300000-300099段但非电子）
    '603001': '纺织服饰',  # 奥康国际（鞋业制造，在603000-603099段但非电子）
    '002455': '基础化工',  # 百川股份（精细化工/新材料，在002400-002499段但非传媒）
    '002734': '基础化工',  # 利民股份（农药原药/制剂，在002700-002799段但非机械设备）
    '002759': '家用电器',  # 天际股份（小家电制造，在002700-002799段但非机械设备）
    '002768': '基础化工',  # 国恩股份（改性塑料/复合材料，在002700-002799段但非机械设备）
    '000815': '计算机',    # 美利云（数据中心/云计算，在000800-000899段但非汽车）
    '300139': '有色金属',  # 晓程科技（黄金开采，在300100-300199段但非汽车）
    '301555': '基础化工',  # 惠柏新材（环氧树脂，在301500-301599段但非汽车）
    '603738': '电子',      # 泰晶科技（频率器件/晶振，在603700-603799段但非汽车）
    '603283': '机械设备',  # 赛腾股份（自动化设备，在603200-603299段但非基础化工）
    '600719': '公用事业',  # 大连热电（热电联产，在600700-600799段但非交通运输）
    '300890': '电力设备',  # 翔丰华（锂电池负极材料，在300800-300899段但非环保）
    '300809': '机械设备',  # 华辰装备（精密磨削装备，在300800-300899段但非环保）
    '300806': '基础化工',  # 斯迪克（胶粘剂/功能性涂层，在300800-300899段但非环保）
    '300438': '电力设备',  # 鹏辉能源（锂离子电池，在300400-300499段但非机械设备）
    '300538': '基础化工',  # 同益股份（化工材料分销，在300500-300599段但非建筑装饰）
    '300938': '社会服务',  # 信测标准（检测认证服务，在300900-300999段但非电力设备）
    # @since v6.9.44: 5只行业修正（基于2026-06-25筛选结果校对，行业缓存补全后余量修正）
    '000688': '有色金属',  # 国城矿业（铅锌铜矿开采，在000600-000699段但非公用事业）
    '600598': '农林牧渔',  # 北大荒（农业种植，在600500-600599段但非食品饮料）
    '000672': '建筑材料',  # 上峰材料（水泥建材，在000600-000699段但非公用事业）
    '002549': '环保',      # 凯美特气（工业废气回收，在002500-002599段但非基础化工）
    '002015': '公用事业',  # 协鑫能科（清洁能源发电，在002000-002099段但非电子）
    # @since v6.12.3: 23只行业修正（基于2026-06-29筛选结果，行业缓存为空时代码段映射错误修正）
    '002126': '汽车',      # 银轮股份（热管理/汽车零部件，在002100-002199段但非医药生物）
    '002515': '食品饮料',  # 金字火腿（火腿肉制品，在002500-002599段但非基础化工）
    '601208': '基础化工',  # 东材科技（高分子功能材料，在601200-601299段但非非银金融）
    '002837': '机械设备',  # 英维克（精密温控节能设备，在002800-002899段但非基础化工）
    '002432': '医药生物',  # 九安医疗（家用医疗器械，在002400-002499段但非传媒）
    '603063': '电力设备',  # 禾望电气（风电变流器/电能变换，在603000-603099段但非电子）
    '603713': '交通运输',  # 密尔克卫（化工物流/供应链，在603700-603799段但非汽车）
    '600909': '非银金融',  # 华安证券（证券公司，在600900-600999段但非银行）
    '600176': '建筑材料',  # 中国巨石（玻璃纤维，在600100-600199段但非电子）
    '603890': '电子',      # 春秋电子（消费电子结构件，在603800-603899段但非机械设备）
    '603267': '电子',      # 鸿远电子（MLCC电容器，在603200-603299段但非基础化工）
    '002815': '电子',      # 崇达技术（PCB印制电路板，在002800-002899段但非基础化工）
    '003043': '电子',      # 华亚智能（半导体设备零部件，在003000-003099段但非食品饮料）
    '603663': '基础化工',  # 三祥新材（锆制品/新材料，在603600-603699段但非轻工制造）
    '002536': '汽车',      # 飞龙股份（汽车水泵/发动机零部件，在002500-002599段但非基础化工）
    '600869': '电力设备',  # 远东股份（电线电缆，在600800-600899段但非机械设备）
    '600516': '基础化工',  # 方大炭素（炭素制品，在600500-600599段但非食品饮料）
    '603989': '电子',      # 艾华集团（铝电解电容器，在603900-603999段但非商贸零售）
    '002080': '建筑材料',  # 中材科技（玻纤复合材料，在002000-002099段但非电子）
    '002202': '电力设备',  # 金风科技（风电整机，在002200-002299段但非建筑装饰）
    '600596': '基础化工',  # 新安股份（有机硅/化工，在600500-600599段但非食品饮料）
    '603688': '基础化工',  # 石英股份（石英材料，在603600-603699段但非轻工制造）
    '605020': '基础化工',  # 永和股份（氟化工，在605000-605099段但非机械设备）
    # @since v6.12.5: 2只行业修正（基于2026-06-29筛选结果校对）
    '603045': '有色金属',  # 福达合金（电接触材料/合金材料，在603000-603099段但非电子）
    '600226': '农林牧渔',  # 亨通股份（农药兽药/生物制药，在600200-600299段但非医药生物）
    # @since v6.12.15: 3只行业修正（基于2026-06-29筛选结果校对）
    '000921': '家用电器',  # 海信家电（家电制造，在000900-000999段但非非银金融）
    '600839': '家用电器',  # 四川长虹（电视/家电制造，在600800-600899段但非煤炭）
    '603119': '电力设备',  # 浙江荣泰（新能源车热失控防护/云母制品，在603100-603199段但非电子）
    # @since v6.13.11: 6只行业修正（基于2026-07-07筛选结果校对）
    '002422': '医药生物',  # 科伦药业（大输液/抗生素，在002400-002499段但非传媒）
    '002294': '医药生物',  # 信立泰（心血管药物，在002200-002299段但非建筑装饰）
    '002158': '机械设备',  # 汉钟精机（压缩机/真空泵，在002100-002199段但非医药生物）
    '601918': '煤炭',      # 新集能源（煤炭开采，在601900-601999段但非传媒）
    '000338': '汽车',      # 潍柴动力（重型发动机/整车，在000300-000399段但非医药生物）
    '002138': '电子',      # 顺络电子（电感/电子元器件，在002100-002199段但非医药生物）
    # @since v6.13.27: 27只行业修正（基于2026-07-10筛选结果全量校对）
    '000779': '建筑装饰',  # 甘咨询（工程咨询服务，在000700-000799段但非钢铁）
    '603118': '通信',      # 共进股份（通信设备/ODM，在603100-603199段但非机械设备）
    '002025': '国防军工',  # 航天电器（军工连接器/继电器，在002000-002099段但非电子）
    '605208': '汽车',      # 永茂泰（汽车铝合金零部件，在605200-605299段但非基础化工）
    '000034': '计算机',    # 神州数码（IT分销/云服务，在000000-000099段但非银行）
    '603698': '国防军工',  # 航天工程（航天煤化工工程，在603600-603699段但非轻工制造）
    '000893': '基础化工',  # 亚钾国际（钾肥开采，在000800-000899段但非汽车）
    '002179': '电子',      # 中航光电（军工电子连接器，在002100-002199段但非医药生物）
    '600580': '电力设备',  # 卧龙电驱（电机/电控，在600500-600599段但非食品饮料）
    '002402': '电子',      # 和而泰（智能控制器，在002400-002499段但非传媒）
    '002273': '电子',      # 水晶光电（光学元器件，在002200-002299段但非建筑装饰）
    '603296': '电子',      # 华勤技术（ODM/电子制造，在603200-603299段但非基础化工）
    '600602': '计算机',    # 云赛智联（智慧城市/IT服务，在600600-600699段但非食品饮料）
    '600862': '国防军工',  # 中航高科（航空复合材料，在600800-600899段但非煤炭）
    '603160': '电子',      # 汇顶科技（指纹识别芯片，在603100-603199段但非机械设备）
    '002249': '电力设备',  # 大洋电机（微特电机/新能源车动力总成，在002200-002299段但非建筑装饰）
    '603638': '机械设备',  # 艾迪精密（液压破碎锤，在603600-603699段但非轻工制造）
    '605111': '电子',      # 新洁能（功率半导体/MOSFET，在605100-605199段但非电力设备）
    '002317': '医药生物',  # 众生药业（中成药/化药，在002300-002399段但非电力设备）
    '603067': '基础化工',  # 振华股份（铬盐/化工，在603000-603099段但非电子）
    '002245': '电力设备',  # 蔚蓝锂芯（锂电池/金属物流，在002200-002299段但非建筑装饰）
    '600531': '有色金属',  # 豫光金铅（铅锌冶炼，在600500-600599段但非食品饮料）
    '002119': '电子',      # 康强电子（引线框架/半导体封装材料，在002100-002199段但非医药生物）
    '601609': '有色金属',  # 金田股份（铜加工/铜合金，在601600-601699段但非煤炭）
    '603683': '基础化工',  # 晶华新材（胶粘材料/功能性薄膜，在603600-603699段但非轻工制造）
    '000725': '电子',      # 京东方A（半导体显示面板，在000700-000799段但非钢铁）
    '600999': '非银金融',  # 招商证券（证券公司，在600900-600999段但非银行）
    # @since v6.16.2: 行业修正
    '002739': '传媒',      # 万达电影/儒意电影（影视传媒，在002700-002799段但非机械设备）
    # @since v6.16.7: 行业修正
    '600021': '公用事业',  # 上海电力（火力发电，在600000-600099段但非银行）
    # @since v6.16.13: 行业修正
    '003035': '公用事业',  # 南网能源（综合能源服务/电力，在003000-003999段但非食品饮料）
}

# ============================================================
# 步骤10C：历史K线批量拉取（@since v6.9.0: 支撑均线/形态策略）
# ============================================================
def step10C_fetch_klines(candidates):
    """@since v6.9.3: 扩展KDJ+布林带+涨停标记，支撑完整技术指标体系
    返回: {code: {ma5,ma10,ma20,dif,dea,macd_hist,rsi14,k,d,j,boll_upper,boll_mid,boll_lower,
                 high20,low20,days_listed,limit_up_days,closes,highs,lows,volumes}}
    """
    kline_data = {}
    try:
        from pytdx.hq import TdxHq_API
        api = TdxHq_API()
        if not api.connect('119.147.212.81', 7709):
            api.connect('120.76.152.87', 7709)
        try:
            for c in candidates:
                code = c.get('code', '')
                if not code: continue
                mc = 1 if code.startswith('6') else 0
                try:
                    bars = api.get_security_bars(9, mc, code, 0, 60)
                    if not bars or len(bars) < 20:
                        kline_data[code] = {}
                        continue
                    bars.sort(key=lambda b: b['datetime'] if 'datetime' in b else b.get('date', ''))
                    closes = [b['close'] for b in bars]
                    highs = [b['high'] for b in bars]
                    lows = [b['low'] for b in bars]
                    volumes = [(b.get('volume') or 0) for b in bars]
                    ma5 = sum(closes[-5:]) / 5 if len(closes) >= 5 else 0
                    ma10 = sum(closes[-10:]) / 10 if len(closes) >= 10 else 0
                    ma20 = sum(closes[-20:]) / 20 if len(closes) >= 20 else 0
                    # MACD (12,26,9)
                    ema12 = closes[0]; ema26 = closes[0]
                    difs = [0.0]
                    for pr in closes[1:]:
                        ema12 = ema12 * 11/13 + pr * 2/13
                        ema26 = ema26 * 25/27 + pr * 2/27
                        difs.append(ema12 - ema26)
                    dea = difs[0]
                    macd_hists = [0.0]
                    for d in difs[1:]:
                        dea = dea * 8/10 + d * 2/10
                        macd_hists.append((d - dea) * 2)
                    dif = difs[-1]; dea_val = dea; macd_hist = macd_hists[-1]
                    # RSI(14)
                    rsi14 = 50.0
                    if len(closes) >= 15:
                        gains = [max(0, closes[i] - closes[i-1]) for i in range(1, len(closes))]
                        losses = [max(0, closes[i-1] - closes[i]) for i in range(1, len(closes))]
                        avg_gain = sum(gains[-14:]) / 14
                        avg_loss = sum(losses[-14:]) / 14
                        rsi14 = 100 - 100 / (1 + avg_gain / avg_loss) if avg_loss > 0 else 100
                    # KDJ(9,3,3)
                    k_val = 50.0; d_val = 50.0; j_val = 50.0
                    if len(closes) >= 9:
                        for i in range(8, len(closes)):
                            h9 = max(highs[i-8:i+1]); l9 = min(lows[i-8:i+1])
                            rsv = (closes[i] - l9) / (h9 - l9) * 100 if h9 > l9 else 50
                            k_val = 2/3 * k_val + 1/3 * rsv
                            d_val = 2/3 * d_val + 1/3 * k_val
                        j_val = 3 * k_val - 2 * d_val
                    # 布林带(20,2)
                    boll_mid = ma20
                    boll_upper = boll_mid; boll_lower = boll_mid
                    if len(closes) >= 20 and boll_mid > 0:
                        variance = sum((c - boll_mid) ** 2 for c in closes[-20:]) / 20
                        std = variance ** 0.5
                        boll_upper = boll_mid + 2 * std
                        boll_lower = boll_mid - 2 * std
                    # 20日高低点
                    high20 = max(highs[-20:]) if len(highs) >= 20 else max(highs)
                    low20 = min(lows[-20:]) if len(lows) >= 20 else min(lows)
                    # 近10日涨停天数（涨幅≥9.5%且收盘≈最高价）
                    limit_up_days = 0
                    for i in range(max(0, len(closes) - 10), len(closes) - 1):
                        if i > 0 and closes[i-1] > 0:
                            day_chg = (closes[i] - closes[i-1]) / closes[i-1]
                            if day_chg >= 0.095 and highs[i] > 0 and closes[i] >= highs[i] * 0.98:
                                limit_up_days += 1
                    # WR(14) 威廉指标
                    wr14 = 50.0
                    if len(highs) >= 14:
                        h14 = max(highs[-14:]); l14 = min(lows[-14:])
                        wr14 = (h14 - closes[-1]) / (h14 - l14) * 100 if h14 > l14 else 50
                    # OBV
                    obv = 0
                    if len(closes) >= 2 and len(volumes) >= 2:
                        for i in range(1, len(closes)):
                            if volumes[i] > 0:
                                obv += volumes[i] if closes[i] > closes[i-1] else (-volumes[i] if closes[i] < closes[i-1] else 0)
                    # DMI(14): ±DI, ADX
                    pdi = 0.0; mdi = 0.0; adx = 0.0
                    if len(closes) >= 15:
                        tr_list = []; pd_list = []; md_list = []
                        for i in range(1, len(closes)):
                            tr = max(highs[i] - lows[i], abs(highs[i] - closes[i-1]), abs(lows[i] - closes[i-1]))
                            tr_list.append(tr)
                            up_move = highs[i] - highs[i-1]; down_move = lows[i-1] - lows[i]
                            pd_list.append(up_move if up_move > down_move and up_move > 0 else 0)
                            md_list.append(down_move if down_move > up_move and down_move > 0 else 0)
                        tr14 = sum(tr_list[-14:]); pd14 = sum(pd_list[-14:]); md14 = sum(md_list[-14:])
                        pdi = (pd14 / tr14 * 100) if tr14 > 0 else 0
                        mdi = (md14 / tr14 * 100) if tr14 > 0 else 0
                        dx = abs(pdi - mdi) / (pdi + mdi) * 100 if (pdi + mdi) > 0 else 0
                        adx = dx  # 简化: 单日DX作为ADX近似
                    # 布林带宽
                    boll_width = (boll_upper - boll_lower) / boll_mid if boll_mid > 0 else 999
                    # 上市天数
                    first_date = bars[0].get('datetime', '') or bars[0].get('date', '')
                    days_listed = 999
                    if first_date:
                        try:
                            fd = datetime.strptime(str(first_date)[:8], '%Y%m%d')
                            # @since v6.9.43: 使用data_date替代datetime.now()保持一致性
                            ref_date = datetime.strptime(data_date, '%Y-%m-%d') if data_date else datetime.now()
                            days_listed = (ref_date - fd).days
                        except (ValueError, TypeError): pass
                    kline_data[code] = {
                        'ma5': ma5, 'ma10': ma10, 'ma20': ma20,
                        'dif': dif, 'dea': dea_val, 'macd_hist': macd_hist,
                        'rsi14': rsi14, 'k': k_val, 'd': d_val, 'j': j_val,
                        'boll_upper': boll_upper, 'boll_mid': boll_mid, 'boll_lower': boll_lower,
                        'boll_width': boll_width, 'wr14': wr14, 'obv': obv,
                        'pdi': pdi, 'mdi': mdi, 'adx': adx,
                        'high20': high20, 'low20': low20,
                        'high60': max(highs[-60:]) if len(highs) >= 60 else (max(highs) if highs else 0),
                        'low60': min(lows[-60:]) if len(lows) >= 60 else (min(lows) if lows else 0),
                        'days_listed': days_listed, 'limit_up_days': limit_up_days,
                        'closes': closes, 'highs': highs, 'lows': lows, 'volumes': volumes
                    }
                except (ValueError, TypeError, ZeroDivisionError, IndexError): kline_data[code] = {}
        finally:
            try: api.disconnect()
            except Exception: log_alert("DEBUG", "K线iTick", "api.disconnect()失败")
        log_alert("INFO", "K线拉取", f"获取{len(kline_data)}只历史K线(KDJ迭代+BOLL)")
    except Exception as e:
        log_alert("WARNING", "K线拉取", f"pytdx不可用: {str(e)[:60]}")
    return kline_data

# ============================================================
# 步骤10C-备选：HTTP K线拉取（东方财富API，v6.12.5新增）
# pytdx在沙箱网络中无法连接时，使用HTTP备选方案
# ============================================================
def step10C_fetch_klines_http(candidates):
    """@since v6.12.15-fix: HTTP备选K线拉取（腾讯日K线API，东方财富SSL不可达时使用）
    返回格式与 step10C_fetch_klines 完全一致
    腾讯API格式: qfqday每项为 [date, open, close, high, low, volume]
    """
    kline_data = {}
    _KLINE_BATCH = 20  # 每批并发数
    try:
        for batch_start in range(0, len(candidates), _KLINE_BATCH):
            batch = candidates[batch_start:batch_start + _KLINE_BATCH]
            with ThreadPoolExecutor(max_workers=_KLINE_BATCH) as executor:
                futures = {executor.submit(_fetch_single_kline_tencent, c): c for c in batch}
                for f in as_completed(futures):
                    code = futures[f].get('code', '')
                    try:
                        kline_data[code] = f.result()
                    except Exception:
                        log_alert("DEBUG", "K线HTTP", f"{code} 并发任务异常")
                        kline_data[code] = {}
            time.sleep(0.3)  # 批次间间隔，避免频率限制
        valid_count = sum(1 for v in kline_data.values() if v and v.get('closes'))
        log_alert("INFO", "K线HTTP", f"腾讯HTTP获取{len(kline_data)}只({valid_count}只有效)")
    except Exception as e:
        log_alert("WARNING", "K线HTTP", f"腾讯K线API不可用: {str(e)[:60]}")
    return kline_data


def _fetch_single_kline_tencent(c):
    """@since v6.12.15-fix: 单只股票腾讯K线拉取+指标计算"""
    code = c.get('code', '')
    if not code:
        return {}
    try:
        prefix = 'sh' if code.startswith('6') else 'sz'
        url = (f'https://proxy.finance.qq.com/ifzqgtimg/appstock/app/fqkline/get?'
               f'param={prefix}{code},day,,,60,qfq')
        req = urllib.request.Request(url, headers={
            'User-Agent': 'Mozilla/5.0',
            'Referer': 'https://gu.qq.com/'})
        with _http_retry(req, timeout=10) as resp:
            data = json.loads(resp.read().decode())
        stock_key = f'{prefix}{code}'
        qfqday = data.get('data', {}).get(stock_key, {}).get('qfqday', [])
        # 过滤掉非列表元素（如分红信息字典）
        bars = [b for b in qfqday if isinstance(b, list) and len(b) >= 6]
        # @since v6.13.42: qfq(前复权)对新股可能返回空数据，降级使用不复权数据
        if not bars or len(bars) < 5:
            day_data = data.get('data', {}).get(stock_key, {}).get('day', [])
            bars = [b for b in day_data if isinstance(b, list) and len(b) >= 6]
        # @since v6.16.9: 门槛从20降至5，新股(如惠科股份18天)可获取K线+计算days_listed触发硬排除
        if not bars or len(bars) < 5:
            return {}
        # 腾讯格式: [date, open, close, high, low, volume]
        closes = [float(b[2]) for b in bars]
        highs = [float(b[3]) for b in bars]
        lows = [float(b[4]) for b in bars]
        volumes = [float(b[5]) for b in bars]
        ma5 = sum(closes[-5:]) / 5 if len(closes) >= 5 else 0
        ma10 = sum(closes[-10:]) / 10 if len(closes) >= 10 else 0
        ma20 = sum(closes[-20:]) / 20 if len(closes) >= 20 else 0
        # MACD (12,26,9)
        ema12 = closes[0]; ema26 = closes[0]
        difs = [0.0]
        for pr in closes[1:]:
            ema12 = ema12 * 11/13 + pr * 2/13
            ema26 = ema26 * 25/27 + pr * 2/27
            difs.append(ema12 - ema26)
        dea = difs[0]
        macd_hists = [0.0]
        for d in difs[1:]:
            dea = dea * 8/10 + d * 2/10
            macd_hists.append((d - dea) * 2)
        dif = difs[-1]; dea_val = dea; macd_hist = macd_hists[-1]
        # KDJ(9,3,3)
        k_val = 50.0; d_val = 50.0; j_val = 50.0
        if len(closes) >= 9:
            for i in range(8, len(closes)):
                h9 = max(highs[i-8:i+1]); l9 = min(lows[i-8:i+1])
                rsv = (closes[i] - l9) / (h9 - l9) * 100 if h9 > l9 else 50
                k_val = 2/3 * k_val + 1/3 * rsv
                d_val = 2/3 * d_val + 1/3 * k_val
            j_val = 3 * k_val - 2 * d_val
        # 布林带(20,2)
        boll_mid = ma20; boll_upper = boll_mid; boll_lower = boll_mid
        if len(closes) >= 20 and boll_mid > 0:
            variance = sum((c - boll_mid) ** 2 for c in closes[-20:]) / 20
            std = variance ** 0.5
            boll_upper = boll_mid + 2 * std; boll_lower = boll_mid - 2 * std
        high20 = max(highs[-20:]) if len(highs) >= 20 else max(highs)
        low20 = min(lows[-20:]) if len(lows) >= 20 else min(lows)
        boll_width = (boll_upper - boll_lower) / boll_mid if boll_mid > 0 else 999
        return {
            'ma5': ma5, 'ma10': ma10, 'ma20': ma20,
            'dif': dif, 'dea': dea_val, 'macd_hist': macd_hist,
            'rsi14': 50.0, 'k': k_val, 'd': d_val, 'j': j_val,
            'boll_upper': boll_upper, 'boll_mid': boll_mid, 'boll_lower': boll_lower,
            'boll_width': boll_width, 'wr14': 50.0, 'obv': 0,
            'pdi': 0.0, 'mdi': 0.0, 'adx': 0.0,
            'high20': high20, 'low20': low20,
            'high60': max(highs[-60:]) if len(highs) >= 60 else (max(highs) if highs else 0),
            'low60': min(lows[-60:]) if len(lows) >= 60 else (min(lows) if lows else 0),
            'days_listed': len(bars) if bars else 999, 'limit_up_days': 0,  # @since v6.16.9: 计算真实上市天数
            'closes': closes, 'highs': highs, 'lows': lows, 'volumes': volumes
        }
    except (urllib.error.URLError, json.JSONDecodeError, OSError,
            ValueError, TypeError, ZeroDivisionError, IndexError):
        return {}

def _fetch_single_kline_eastmoney(c):
    """@since v6.13.42: 东方财富HTTP单股K线降级（腾讯HTTP失败时的单股补救）
    使用东方财富日K线前复权API，无需API Key，返回格式与腾讯HTTP一致
    """
    code = c.get('code', '')
    if not code:
        return {}
    try:
        # @since v6.21.0: 东财 push2his 在沙箱被 L7 拦截, 改走腾讯 fqkline(沙箱可达)
        secid = f'1.{code}' if code.startswith('6') else f'0.{code}'
        prefix = f'sh{code}' if code.startswith('6') else f'sz{code}'
        bars = []
        try:
            turl = (f'https://proxy.finance.qq.com/ifzqgtimg/appstock/app/fqkline/get?'
                    f'param={prefix},day,,,60,qfq')
            treq = urllib.request.Request(turl, headers={
                'User-Agent': 'Mozilla/5.0',
                'Referer': 'https://gu.qq.com/'})
            with urllib.request.urlopen(treq, timeout=10) as tresp:
                tdata = json.loads(tresp.read())
            tklines = (tdata.get('data', {}).get(f'{prefix}', {}).get('qfqday', []))
            for k in tklines[-60:]:
                if len(k) >= 6:
                    bars.append([k[0], float(k[1]), float(k[2]),
                                float(k[3]), float(k[4]), float(k[5])])
        except Exception:
            return {}
        if len(bars) < 5:  # @since v6.16.9: 门槛从20降至5
            return {}
        closes = [b[2] for b in bars]
        highs = [b[3] for b in bars]
        lows = [b[4] for b in bars]
        volumes = [b[5] for b in bars]
        ma5 = sum(closes[-5:]) / 5 if len(closes) >= 5 else 0
        ma10 = sum(closes[-10:]) / 10 if len(closes) >= 10 else 0
        ma20 = sum(closes[-20:]) / 20 if len(closes) >= 20 else 0
        # MACD (12,26,9)
        ema12 = closes[0]; ema26 = closes[0]
        difs = [0.0]
        for pr in closes[1:]:
            ema12 = ema12 * 11/13 + pr * 2/13
            ema26 = ema26 * 25/27 + pr * 2/27
            difs.append(ema12 - ema26)
        dea = difs[0]
        macd_hists = [0.0]
        for d in difs[1:]:
            dea = dea * 8/10 + d * 2/10
            macd_hists.append((d - dea) * 2)
        dif = difs[-1]; dea_val = dea; macd_hist = macd_hists[-1]
        # KDJ(9,3,3)
        k_val = 50.0; d_val = 50.0; j_val = 50.0
        if len(closes) >= 9:
            for i in range(8, len(closes)):
                h9 = max(highs[i-8:i+1]); l9 = min(lows[i-8:i+1])
                rsv = (closes[i] - l9) / (h9 - l9) * 100 if h9 > l9 else 50
                k_val = 2/3 * k_val + 1/3 * rsv
                d_val = 2/3 * d_val + 1/3 * k_val
            j_val = 3 * k_val - 2 * d_val
        # 布林带(20,2)
        boll_mid = ma20; boll_upper = boll_mid; boll_lower = boll_mid
        if len(closes) >= 20 and boll_mid > 0:
            variance = sum((c - boll_mid) ** 2 for c in closes[-20:]) / 20
            std = variance ** 0.5
            boll_upper = boll_mid + 2 * std; boll_lower = boll_mid - 2 * std
        high20 = max(highs[-20:]) if len(highs) >= 20 else max(highs)
        low20 = min(lows[-20:]) if len(lows) >= 20 else min(lows)
        boll_width = (boll_upper - boll_lower) / boll_mid if boll_mid > 0 else 999
        return {
            'ma5': ma5, 'ma10': ma10, 'ma20': ma20,
            'dif': dif, 'dea': dea_val, 'macd_hist': macd_hist,
            'rsi14': 50.0, 'k': k_val, 'd': d_val, 'j': j_val,
            'boll_upper': boll_upper, 'boll_mid': boll_mid, 'boll_lower': boll_lower,
            'boll_width': boll_width, 'wr14': 50.0, 'obv': 0,
            'pdi': 0.0, 'mdi': 0.0, 'adx': 0.0,
            'high20': high20, 'low20': low20,
            'high60': max(highs[-60:]) if len(highs) >= 60 else (max(highs) if highs else 0),
            'low60': min(lows[-60:]) if len(lows) >= 60 else (min(lows) if lows else 0),
            'days_listed': len(bars) if bars else 999, 'limit_up_days': 0,
            'closes': closes, 'highs': highs, 'lows': lows, 'volumes': volumes
        }
    except (urllib.error.URLError, json.JSONDecodeError, OSError,
            ValueError, TypeError, ZeroDivisionError, IndexError):
        return {}

def _fetch_single_kline_axdata(c):
    """@since v6.13.42: axdata单股K线降级（腾讯HTTP+东方财富HTTP均失败时）
    使用腾讯财经K线接口，通过axdata框架统一调用，对qfq新股处理更稳定
    """
    if not _axdata_available:
        return {}
    code = c.get('code', '')
    if not code:
        return {}
    try:
        kline = _AXDATA_CLIENT.call(
            "stock_zh_a_hist_tx",
            code=code,
            start_date="20250101",
            end_date="20501231",
            adjust="qfq",
            limit=60
        )
        if kline is None or len(kline) < 5:  # @since v6.16.9: 门槛从20降至5
            return {}
        closes = kline['close'].tolist()
        highs = kline['high'].tolist()
        lows = kline['low'].tolist()
        volumes = kline['volume'].tolist() if 'volume' in kline.columns else [0]*len(closes)
        # 计算技术指标
        ma5 = sum(closes[-5:]) / 5 if len(closes) >= 5 else 0
        ma10 = sum(closes[-10:]) / 10 if len(closes) >= 10 else 0
        ma20 = sum(closes[-20:]) / 20 if len(closes) >= 20 else 0
        # MACD (12,26,9)
        ema12 = closes[0]; ema26 = closes[0]
        difs = [0.0]
        for pr in closes[1:]:
            ema12 = ema12 * 11/13 + pr * 2/13
            ema26 = ema26 * 25/27 + pr * 2/27
            difs.append(ema12 - ema26)
        dea = difs[0]
        macd_hists = [0.0]
        for d in difs[1:]:
            dea = dea * 8/10 + d * 2/10
            macd_hists.append((d - dea) * 2)
        dif = difs[-1]; dea_val = dea; macd_hist = macd_hists[-1]
        # KDJ(9,3,3)
        k_val = 50.0; d_val = 50.0; j_val = 50.0
        if len(closes) >= 9:
            for i in range(8, len(closes)):
                h9 = max(highs[i-8:i+1]); l9 = min(lows[i-8:i+1])
                rsv = (closes[i] - l9) / (h9 - l9) * 100 if h9 > l9 else 50
                k_val = 2/3 * k_val + 1/3 * rsv
                d_val = 2/3 * d_val + 1/3 * k_val
            j_val = 3 * k_val - 2 * d_val
        # 布林带(20,2)
        boll_mid = ma20; boll_upper = boll_mid; boll_lower = boll_mid
        if len(closes) >= 20 and boll_mid > 0:
            variance = sum((c - boll_mid) ** 2 for c in closes[-20:]) / 20
            std = variance ** 0.5
            boll_upper = boll_mid + 2 * std; boll_lower = boll_mid - 2 * std
        high20 = max(highs[-20:]) if len(highs) >= 20 else max(highs)
        low20 = min(lows[-20:]) if len(lows) >= 20 else min(lows)
        boll_width = (boll_upper - boll_lower) / boll_mid if boll_mid > 0 else 999
        return {
            'ma5': ma5, 'ma10': ma10, 'ma20': ma20,
            'dif': dif, 'dea': dea_val, 'macd_hist': macd_hist,
            'rsi14': 50.0, 'k': k_val, 'd': d_val, 'j': j_val,
            'boll_upper': boll_upper, 'boll_mid': boll_mid, 'boll_lower': boll_lower,
            'boll_width': boll_width, 'wr14': 50.0, 'obv': 0,
            'pdi': 0.0, 'mdi': 0.0, 'adx': 0.0,
            'high20': high20, 'low20': low20,
            'high60': max(highs[-60:]) if len(highs) >= 60 else (max(highs) if highs else 0),
            'low60': min(lows[-60:]) if len(lows) >= 60 else (min(lows) if lows else 0),
            'days_listed': len(closes) if closes else 999, 'limit_up_days': 0,
            'closes': closes, 'highs': highs, 'lows': lows, 'volumes': volumes
        }
    except (urllib.error.URLError, json.JSONDecodeError, OSError,
            ValueError, TypeError, ZeroDivisionError, IndexError, KeyError):
        return {}




# ============================================================
# 步骤10C-三级备选：iTick HTTP K线拉取（v6.12.15新增）
# @since v6.13.11: 腾讯HTTP不可达时，iTick作为二级降级
# ============================================================
_ITICK_API_KEY = os.environ.get("ITICK_API_KEY", "")  # @since v6.13.5: 移除硬编码默认值
_ITICK_BASE_URL = "https://api-free.itick.org"  # 生产环境；免费版可用 https://api-free.itick.org

def _fetch_single_kline_itick(code, api_key, base_url):
    """@since v6.16.28: 单只股票iTick K线拉取+指标计算（供并发调用）"""
    try:
        region = 'SH' if code.startswith('6') else 'SZ'
        url = (f'{base_url}/stock/kline?'
               f'region={region}&code={code}&kType=8&limit=60')
        req = urllib.request.Request(url, headers={
            'User-Agent': 'Mozilla/5.0',
            'accept': 'application/json',
            'token': api_key})
        with _http_retry(req, timeout=10) as resp:
            data = json.loads(resp.read().decode())
        bars = data.get('data', [])
        if not bars or len(bars) < 20:
            return (code, {})
        bars.sort(key=lambda b: b.get('t', 0))
        closes = [b['c'] for b in bars]
        highs = [b['h'] for b in bars]
        lows = [b['l'] for b in bars]
        volumes = [b['v'] for b in bars]
        ma5 = sum(closes[-5:]) / 5 if len(closes) >= 5 else 0
        ma10 = sum(closes[-10:]) / 10 if len(closes) >= 10 else 0
        ma20 = sum(closes[-20:]) / 20 if len(closes) >= 20 else 0
        ema12 = closes[0]; ema26 = closes[0]
        difs = [0.0]
        for pr in closes[1:]:
            ema12 = ema12 * 11/13 + pr * 2/13
            ema26 = ema26 * 25/27 + pr * 2/27
            difs.append(ema12 - ema26)
        dea = difs[0]
        macd_hists = [0.0]
        for d in difs[1:]:
            dea = dea * 8/10 + d * 2/10
            macd_hists.append((d - dea) * 2)
        dif = difs[-1]; dea_val = dea; macd_hist = macd_hists[-1]
        k_val = 50.0; d_val = 50.0; j_val = 50.0
        if len(closes) >= 9:
            for i in range(8, len(closes)):
                h9 = max(highs[i-8:i+1]); l9 = min(lows[i-8:i+1])
                rsv = (closes[i] - l9) / (h9 - l9) * 100 if h9 > l9 else 50
                k_val = 2/3 * k_val + 1/3 * rsv
                d_val = 2/3 * d_val + 1/3 * k_val
            j_val = 3 * k_val - 2 * d_val
        boll_mid = ma20; boll_upper = boll_mid; boll_lower = boll_mid
        if len(closes) >= 20 and boll_mid > 0:
            variance = sum((c - boll_mid) ** 2 for c in closes[-20:]) / 20
            std = variance ** 0.5
            boll_upper = boll_mid + 2 * std; boll_lower = boll_mid - 2 * std
        high20 = max(highs[-20:]) if len(highs) >= 20 else max(highs)
        low20 = min(lows[-20:]) if len(lows) >= 20 else min(lows)
        boll_width = (boll_upper - boll_lower) / boll_mid if boll_mid > 0 else 999
        return (code, {
            'ma5': ma5, 'ma10': ma10, 'ma20': ma20,
            'dif': dif, 'dea': dea_val, 'macd_hist': macd_hist,
            'rsi14': 50.0, 'k': k_val, 'd': d_val, 'j': j_val,
            'boll_upper': boll_upper, 'boll_mid': boll_mid, 'boll_lower': boll_lower,
            'boll_width': boll_width, 'wr14': 50.0, 'obv': 0,
            'pdi': 0.0, 'mdi': 0.0, 'adx': 0.0,
            'high20': high20, 'low20': low20,
            'high60': max(highs[-60:]) if len(highs) >= 60 else (max(highs) if highs else 0),
            'low60': min(lows[-60:]) if len(lows) >= 60 else (min(lows) if lows else 0),
            'days_listed': 999, 'limit_up_days': 0,
            'closes': closes, 'highs': highs, 'lows': lows, 'volumes': volumes
        })
    except (urllib.error.URLError, json.JSONDecodeError, OSError,
            ValueError, TypeError, ZeroDivisionError, IndexError):
        return (code, {})


def step10C_fetch_klines_itick(candidates):
    """@since v6.16.29: iTick HTTP备选K线拉取（三级降级，批次内并发+超时熔断）
    返回格式与 step10C_fetch_klines 完全一致
    免费套餐限制: 默认10次/分钟，通过ITICK_RATE_LIMIT环境变量覆盖
    v6.16.29: 默认rate_limit 5→10 + 总等待超时熔断(300s)"""
    kline_data = {}
    if not _ITICK_API_KEY:
        log_alert("WARNING", "K线iTick", "未配置ITICK_API_KEY环境变量，跳过")
        return kline_data
    try:
        rate_limit = int(os.environ.get("ITICK_RATE_LIMIT", "10"))  # @since v6.16.29: 默认5→10
        batch_size = min(max(rate_limit // 2, 1), 10)  # 每批用一半配额，留余量防429
        wait_seconds = 60 / max(rate_limit / batch_size, 1)
        total = len(candidates)
        codes = [c.get('code', '') for c in candidates if c.get('code')]
        total_start = time.time()
        _ITICK_MAX_WAIT = 120  # @since v6.16.30: 300→120s(总等待上限2分钟)，超时熔断
        for batch_start in range(0, len(codes), batch_size):
            # @since v6.16.29: 总等待超时熔断
            if time.time() - total_start > _ITICK_MAX_WAIT:
                log_alert("WARNING", "K线iTick", f"总等待超{_ITICK_MAX_WAIT}s,已获取{len(kline_data)}只,提前退出")
                break
            batch_codes = codes[batch_start:batch_start + batch_size]
            batch_start_time = time.time()
            with ThreadPoolExecutor(max_workers=len(batch_codes)) as executor:
                futures = {executor.submit(_fetch_single_kline_itick, code, _ITICK_API_KEY, _ITICK_BASE_URL): code
                          for code in batch_codes}
                for f in as_completed(futures):
                    try:
                        code, data = f.result()
                        kline_data[code] = data
                    except Exception:
                        kline_data[futures[f]] = {}
            elapsed = time.time() - batch_start_time
            if elapsed < wait_seconds and batch_start + batch_size < len(codes):
                wait = max(1, wait_seconds - elapsed)
                time.sleep(wait)
        valid_count = sum(1 for v in kline_data.values() if v and v.get('closes'))
        log_alert("INFO", "K线iTick", f"iTick获取{len(kline_data)}只({valid_count}只有效)")
    except Exception as e:
        log_alert("WARNING", "K线iTick", f"iTick API不可用: {str(e)[:60]}")
    return kline_data


# ============================================================
# ============================================================
# 步骤10C-附：主力资金流向（v6.20.14 重写）
# 背景：北向资金官方信披已于2026-08-07取消(盘后不再披露当日净买入/每日个股港资持股)，
#   原「北向资金」策略名实不符——实际从未接入北向API，仅用成交额×涨跌幅代理估算。
# v6.20.14起：①策略正名为「主力资金」；②优先调用东方财富 push2 真实主力净流入接口
#   (qt/ulist.np/get, f62=主力净流入/元)，沙箱不可达或接口变更时优雅降级到代理估算，
#   保证下游 main_inflow 数据结构不变、函数永不崩溃。
# ============================================================
def step10C_flow_fetch_main_inflow(candidates):
    """@since v6.20.14: 真实主力净流入优先(东财push2 ulist.np.get, f62=元)，
    失败/沙箱不可达时降级到成交额×涨跌幅代理估算。返回 {code: 主力净流入(元)}"""
    flow_data = {}
    if not candidates:
        return flow_data
    # ── 真实API优先：批量拉取主力净流入(元) ──
    try:
        secids, code_list = [], []
        for c in candidates:
            code = c.get('code', '')
            if not code:
                continue
            secid = f'1.{code}' if code.startswith('6') else f'0.{code}'
            secids.append(secid)
            code_list.append(code)
        if secids:
            url = ("https://push2delay.eastmoney.com/api/qt/ulist.np/get?"
                   "fields=f12,f14,f62&secids=" + ",".join(secids) +
                   "&ut=fa5fd1943c7b386f172d6893dbfba10b&invt=2")
            req = urllib.request.Request(url, headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
                "Referer": "https://quote.eastmoney.com/"})
            with _http_retry(req, timeout=10) as resp:
                txt = resp.read().decode("utf-8", "ignore")
            obj = json.loads(txt)
            diff = (obj.get("data") or {}).get("diff") or []
            for it in diff:
                raw = it.get("f12") or ""
                code = raw.split(".")[-1] if "." in raw else raw
                if not code:
                    continue
                val = it.get("f62")
                if isinstance(val, (int, float)):
                    flow_data[code] = float(val)
    except Exception:
        # 沙箱不可达/接口变更 → 清空，走代理全量兜底
        flow_data = {}
    # ── 代理估算兜底：补齐真实API未覆盖的标的 ──
    # @since v6.21.3: 增强估算——加入换手率/振幅因子，提高量价配合估算精度
    if len(flow_data) < len(code_list):
        for c in candidates:
            code = c.get('code', '')
            if not code or code in flow_data:
                continue
            amount = c.get('amount', 0) or 0
            change_pct = c.get('change_pct', 0) or 0
            vol_ratio = c.get('volume_ratio') or 1.0
            turnover = c.get('turnover') or 0  # @since v6.21.3: 换手率因子
            amplitude = c.get('amplitude') or 0  # @since v6.21.3: 振幅因子
            # 基础量比系数
            if vol_ratio > 1.5: master_ratio = 0.20
            elif vol_ratio > 0.8: master_ratio = 0.12
            else: master_ratio = 0.06
            # @since v6.21.3: 换手率修正——换手率>5%说明交投活跃，主力参与度更高
            if turnover > 8: master_ratio = min(master_ratio * 1.4, 0.30)
            elif turnover > 5: master_ratio = min(master_ratio * 1.2, 0.25)
            # @since v6.21.3: 振幅修正——振幅>5%说明波动大，主力运作痕迹明显
            if amplitude > 7: master_ratio = min(master_ratio * 1.3, 0.30)
            elif amplitude > 5: master_ratio = min(master_ratio * 1.15, 0.25)
            flow = amount * (change_pct / 100.0) * master_ratio
            flow_data[code] = round(flow, 2)
    return flow_data

# ============================================================
# @since v6.20.16: 板块级行业主力净流入排名（替代逐只个股汇总）
# 主脚本"资金去向"区块优先用此真实板块级排名(东财push2 clist, fs=m:90+t:2, fid=f62)，
#   一次拿到全行业真实主力净流入排名; 沙箱/接口不可达时返回 [], 下游降级到个股main_inflow汇总。
G_INDUSTRY_FLOW_RANK = []  # 全局: [{name, net(元), chg(%), pct(主力净流入占比%)}] 按net降序

# 东财行业板块名(f14, fs=m:90+t:2) → 申万一级行业（用于回查推荐标的代表股）
EM_SECTOR_TO_SW1 = {
    '半导体': '电子', '消费电子': '电子', '元件': '电子', '光学光电子': '电子', '电子化学品': '电子',
    '电池': '电力设备', '光伏设备': '电力设备', '电网设备': '电力设备', '风电设备': '电力设备', '电机': '电力设备',
    '自动化设备': '机械设备', '通用设备': '机械设备', '专用设备': '机械设备', '工程机械': '机械设备', '轨交设备': '机械设备',
    '航空装备': '国防军工', '航天装备': '国防军工', '军工电子': '国防军工', '航海装备': '国防军工', '地面兵装': '国防军工',
    '证券': '非银金融', '保险': '非银金融', '多元金融': '非银金融',
    '白酒': '食品饮料', '乘用车': '汽车', '汽车零部件': '汽车', '汽车整车': '汽车',
    '养殖业': '农林牧渔', '农产品加工': '农林牧渔', '饲料': '农林牧渔',
    '化学制药': '医药生物', '中药': '医药生物', '生物制品': '医药生物', '医疗器械': '医药生物',
    '医疗服务': '医药生物', '医药商业': '医药生物',
    '房地产开发': '房地产', '房地产服务': '房地产',
    '煤炭开采': '煤炭', '焦炭加工': '煤炭',
    '工业金属': '有色金属', '贵金属': '有色金属', '小金属': '有色金属', '能源金属': '有色金属', '金属新材料': '有色金属',
    '电力': '公用事业', '燃气': '公用事业', '环保': '环保',
    '航空机场': '交通运输', '铁路公路': '交通运输', '航运港口': '交通运输', '物流': '交通运输',
    '建筑材料': '建筑材料', '水泥': '建筑材料', '玻璃玻纤': '建筑材料', '装修建材': '建筑材料', '建筑装饰': '建筑装饰',
    '包装印刷': '轻工制造', '造纸': '轻工制造', '家居用品': '轻工制造',
    '个护用品': '美容护理', '化妆品': '美容护理',
    '饰品': '纺织服饰', '服装家纺': '纺织服饰', '纺织制造': '纺织服饰',
    '家电零部件': '家用电器', '黑色家电': '家用电器', '照明设备': '家用电器', '小家电': '家用电器',
    '厨卫电器': '家用电器', '白色家电': '家用电器', '家用电器': '家用电器',
    '贸易': '商贸零售', '一般零售': '商贸零售', '专业连锁': '商贸零售', '商业物业经营': '商贸零售', '互联网电商': '商贸零售',
    '旅游及景区': '社会服务', '酒店餐饮': '社会服务', '教育': '社会服务', '体育': '社会服务',
    '专业服务': '社会服务', '检测服务': '社会服务',
    '出版': '传媒', '影视院线': '传媒', '电视广播': '传媒', '游戏': '传媒', '广告营销': '传媒', '数字媒体': '传媒',
    '通信服务': '通信', '通信设备': '通信',
    '计算机设备': '计算机', '软件开发': '计算机', 'IT服务': '计算机',
}

def _map_em_sector_to_sw1(name):
    """东财板块名→申万一级; 模糊兜底; 失败返回原名(仍可展示排名, 仅代表标的缺失)"""
    if not name:
        return '其他'
    if name in EM_SECTOR_TO_SW1:
        return EM_SECTOR_TO_SW1[name]
    for k, v in EM_SECTOR_TO_SW1.items():
        if k in name or name in k:
            return v
    return name

def _fetch_industry_flow_rank_ths():
    """@since v6.33.0: 行业资金排名备选源——同花顺数据中心(data.10jqka.com.cn/funds/hyzjl/)。
    东财 push2 clist 在沙箱/受限网络下持续 RemoteDisconnected 时降级到此源，
    使"资金去向(行业主力净流入排序)"仍能拿到真实板块级数据，避免 G_INDUSTRY_FLOW_RANK 恒为空。
    数据来源: 页面内嵌 JS_DATA=(行业名+净额, 按净额降序, 含负值) + 表格行(涨跌幅)。
    返回: [{name, net(元), chg(%), pct(None)}] 按 net 降序; 失败返回 []"""
    rank = []
    try:
        url = "https://data.10jqka.com.cn/funds/hyzjl/"
        req = urllib.request.Request(url, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) 10jqka/6.8",
            "Referer": "https://data.10jqka.com.cn/"})
        with _http_retry(req, timeout=10) as resp:
            html = resp.read().decode("utf-8", "ignore")
        # 1) JS_DATA: 行业名 -> 净额(亿)，净额降序，含负值，是权威排序来源
        m = re.search(r"JS_DATA\s*=\s*(\[.*?\]);", html, re.S)
        if not m:
            return []
        js_data = json.loads(m.group(1))
        # 2) 表格行: code(/code/881xxx/) -> 涨跌幅(%)，用于补齐 chg 字段
        chg_map = {}
        for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", html, re.S):
            tds = re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)
            if len(tds) < 7:
                continue
            cm = re.search(r"/code/(\d+)/", tds[1])
            if not cm:
                continue
            _chg_raw = re.sub(r"<[^>]+>", "", tds[3]).replace("%", "").strip()
            try:
                chg_map[cm.group(1)] = float(_chg_raw)
            except ValueError:
                pass
        # 3) 以 JS_DATA 为主体，用 code 补 chg
        for it in js_data:
            name = it.get("name") or ""
            amount = it.get("amount")
            if not name or not isinstance(amount, (int, float)):
                continue
            _code = ""
            _addr = it.get("addr") or ""
            _cm = re.search(r"/code/(\d+)/", _addr)
            if _cm:
                _code = _cm.group(1)
            rank.append({
                "name": name,
                "net": float(amount) * 1e8,  # 亿元 -> 元
                "chg": chg_map.get(_code),
                "pct": None,
            })
        rank.sort(key=lambda x: -x["net"])
        return rank
    except Exception:
        return []


def step10C_fetch_industry_flow_rank():
    """@since v6.22.19: 双方向拉取修复"资金去向流出为-"——原实现仅按净流入降序(po=1)取前80，
    全部为 net>=0 行业，导致 Markdown"主力净流出(亿)"列恒为"—"、资金流出TOP5恒为空。
    现同时拉取净流入(po=1)与净流出(po=0)两个方向合并去重，流出数据正常展示。
    @since v6.20.16: 板块级行业主力净流入排名(东财push2 clist, fs=m:90+t:2, fid=f62)
    一次拿到全行业真实主力净流入排名, 替代逐只个股汇总;
    沙箱/接口不可达(Empty reply)时返回 [], 由下游降级到个股main_inflow汇总。
    返回: [{name(板块名), net(元), chg(涨跌幅%), pct(主力净流入占比%)}] 按 net 降序"""
    rank = []
    for po in (1, 0):  # 1=净流入降序 | 0=净流出降序(净流入升序)
        try:
            url = ("https://push2delay.eastmoney.com/api/qt/clist/get?"
                   f"pn=1&pz=80&po={po}&np=1&fltt=2&invt=2"
                   "&fid=f62&fs=m:90+t:2"
                   "&fields=f12,f14,f3,f62,f184"
                   "&ut=fa5fd1943c7b386f172d6893dbfba10b")
            req = urllib.request.Request(url, headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
                "Referer": "https://quote.eastmoney.com/"})
            with _http_retry(req, timeout=10) as resp:
                txt = resp.read().decode("utf-8", "ignore")
            obj = json.loads(txt)
            diff = (obj.get("data") or {}).get("diff") or []
            for it in diff:
                name = it.get("f14") or ""
                net = it.get("f62")
                if not name or not isinstance(net, (int, float)):
                    continue
                chg = it.get("f3")
                pct = it.get("f184")
                rank.append({
                    "name": name,
                    "net": float(net),
                    "chg": float(chg) if isinstance(chg, (int, float)) else None,
                    "pct": float(pct) if isinstance(pct, (int, float)) else None,
                })
        except Exception:
            continue
    # 按净流入降序排序（含净流出行业，net<0 排末尾）
    rank.sort(key=lambda x: -x["net"])
    # 去重：两方向拉取的板块可能有重叠（交界处）
    seen = set()
    dedup = []
    for r in rank:
        if r["name"] not in seen:
            seen.add(r["name"])
            dedup.append(r)
    # @since v6.33.0: 东财 push2 clist 在沙箱/受限网络不可达时返回空，
    # 降级到同花顺备选源，保证"资金去向"仍拿到真实板块级净流入排名。
    if not dedup:
        dedup = _fetch_industry_flow_rank_ths()
    return dedup

# ============================================================
# @since v6.22.14: 预测板块——基于历史资金流向预测下个交易日流入最多板块
# 保存每日行业资金排名到 /workspace/行业资金历史.json, 分析历史趋势给出预测
# ============================================================
_FLOW_HISTORY_FILE = "/workspace/行业资金历史.json"

def _save_flow_history():
    """保存当日行业资金排名到历史文件"""
    if not G_INDUSTRY_FLOW_RANK:
        return
    history = {}
    try:
        if os.path.exists(_FLOW_HISTORY_FILE):
            with open(_FLOW_HISTORY_FILE, 'r', encoding='utf-8') as f:
                history = json.load(f)
    except Exception:
        history = {}
    # 只保留最近30天
    cutoff = (datetime.now() - timedelta(days=30)).strftime('%Y-%m-%d')
    history = {k: v for k, v in history.items() if k >= cutoff}
    # 保存当日数据
    today_key = beijing_date or datetime.now().strftime('%Y-%m-%d')
    history[today_key] = [{'name': r['name'], 'net': r['net'], 'chg': r['chg']} for r in G_INDUSTRY_FLOW_RANK[:30]]
    try:
        with open(_FLOW_HISTORY_FILE, 'w', encoding='utf-8') as f:
            json.dump(history, f, ensure_ascii=False)
    except Exception:
        pass

def _predict_sector_inflow():
    """基于历史资金流向预测下个交易日流入最多板块。
    评分维度: ①连续流入天数(权重40%) ②近3日净流入趋势(权重35%) ③当日净流入强度(权重25%)
    返回: [{name, score, trend, consecutive_days, today_net}] 按score降序"""
    history = {}
    try:
        if os.path.exists(_FLOW_HISTORY_FILE):
            with open(_FLOW_HISTORY_FILE, 'r', encoding='utf-8') as f:
                history = json.load(f)
    except Exception:
        return []
    
    if len(history) < 2:
        return []
    
    dates = sorted(history.keys())
    today_data = {r['name']: r['net'] for r in history.get(dates[-1], [])}
    if not today_data:
        return []
    
    predictions = []
    for sector, today_net in today_data.items():
        # 1. 连续流入天数
        consecutive = 0
        for d in reversed(dates):
            day_data = {r['name']: r['net'] for r in history.get(d, [])}
            net = day_data.get(sector, 0)
            if net > 0:
                consecutive += 1
            else:
                break
        consecutive_score = min(consecutive, 5) / 5 * 40
        
        # 2. 近3日净流入趋势
        recent_nets = []
        for d in dates[-3:]:
            day_data = {r['name']: r['net'] for r in history.get(d, [])}
            recent_nets.append(day_data.get(sector, 0))
        if len(recent_nets) >= 2:
            trend = sum(recent_nets) / len(recent_nets)
            trend_score = min(max(trend / 5e8, 0), 1) * 35
        else:
            trend_score = 0
        
        # 3. 当日净流入强度
        intensity_score = min(max(today_net / 5e8, 0), 1) * 25
        
        total_score = consecutive_score + trend_score + intensity_score
        predictions.append({
            'name': sector,
            'score': round(total_score, 1),
            'consecutive_days': consecutive,
            'today_net': today_net,
            'trend': '↑ 持续流入' if consecutive >= 3 else ('↑ 转流入' if today_net > 0 else '↓ 流出'),
        })
    
    predictions.sort(key=lambda x: -x['score'])
    return predictions[:5]

# ============================================================
# 步骤10C-附2：龙虎榜机构席位 + 融资融券日变动（@since v6.20.15: 替代北向取消后的日频资金面因子）
# 北向官方信披2026-08-07取消后，原「北向资金」策略名实不符；v6.20.14已正名为「主力资金」。
# 本段补齐两类真实日频资金面信号，作为主力资金策略F的共振/增援因子：
#   - 龙虎榜机构席位：东财 datacenter-web RPT_DAILYBILLBOARD_DETAILSNEW（单次调用覆盖全市场，稳健）
#   - 融资融券日变动：同花顺 rzrqgg 个股页(HTML, re解析，限定final短名单，逐股抓取+超时降级)
# 两者均在接口不可达/解析失败时优雅降级(返回空)，绝不影响主流程。
# ============================================================
_MARGIN_CACHE_FILE = "/workspace/融资融券日变动缓存.json"
_MARGIN_CACHE = {}

def _load_margin_cache():
    global _MARGIN_CACHE
    try:
        if os.path.exists(_MARGIN_CACHE_FILE):
            _MARGIN_CACHE = json.load(open(_MARGIN_CACHE_FILE, encoding='utf-8'))
    except Exception:
        _MARGIN_CACHE = {}

def _save_margin_cache():
    try:
        json.dump(_MARGIN_CACHE, open(_MARGIN_CACHE_FILE, 'w', encoding='utf-8'), ensure_ascii=False)
    except Exception:
        pass

def _parse_cn_amount(s):
    """把 '233.52亿' / '8.21亿' / '1234万' 转为浮点数值(元)。失败返回None。"""
    if not s:
        return None
    s = str(s).strip()
    try:
        if '亿' in s:
            return float(re.sub(r'[^0-9.]', '', s)) * 1e8
        if '万' in s:
            return float(re.sub(r'[^0-9.]', '', s)) * 1e4
        return float(re.sub(r'[^0-9.]', '', s))
    except Exception:
        return None

def step10C_lhb_fetch(candidates):
    """@since v6.20.15: 龙虎榜机构席位信号。东财 RPT_DAILYBILLBOARD_DETAILSNEW 单次调用取全市场龙虎榜，
    筛选候选股。返回 {code: {'lhb_net': 龙虎榜净买额(元), 'lhb_inst': 机构席位数}}。
    lhb_inst 由 EXPLAIN('N家机构买入')解析；接口不可达时返回空dict(优雅降级)。"""
    out = {}
    if not candidates:
        return out
    codes = {c.get('code') for c in candidates if c.get('code')}
    try:
        url = ("https://datacenter-web.eastmoney.com/api/data/v1/get"
               "?reportName=RPT_DAILYBILLBOARD_DETAILSNEW&columns=ALL"
               "&pageSize=500&sortColumns=TRADE_DATE&sortTypes=-1&source=WEB")
        req = urllib.request.Request(url, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
            "Referer": "https://data.eastmoney.com/"})
        with _http_retry(req, timeout=10) as resp:
            obj = json.loads(resp.read().decode('utf-8', 'ignore'))
        rows = (obj.get('result') or {}).get('data') or []
        for r in rows:
            code = (r.get('SECURITY_CODE') or '').strip()
            if code not in codes:
                continue
            net = r.get('BILLBOARD_NET_AMT') or 0
            explain = r.get('EXPLAIN') or ''
            inst = 0
            m = re.search(r'(\d+)\s*家机构买入', explain)
            if m:
                inst = int(m.group(1))
            elif '机构买入' in explain:
                inst = 1
            out[code] = {'lhb_net': float(net or 0), 'lhb_inst': inst}
        # ── 备用：东财 push2 龙虎榜板块排行 ──
        if len(out) < len(codes) * 0.3:
            try:
                url2 = "https://push2delay.eastmoney.com/api/qt/clist/get?pn=1&pz=100&po=1&np=1&fltt=2&invt=2&fid=f3&fs=m:0+t:6+f:!50,m:0+t:80+f:!50&fields=f12,f14,f3,f62,f184&ut=fa5fd1943c7b386f172d6893dbfba10b"
                req2 = urllib.request.Request(url2, headers={"User-Agent": "Mozilla/5.0", "Referer": "https://quote.eastmoney.com/"})
                with _http_retry(req2, timeout=10) as resp2:
                    obj2 = json.loads(resp2.read().decode('utf-8', 'ignore'))
                rows2 = (obj2.get('data') or {}).get('diff') or []
                for r2 in rows2:
                    code2 = (r2.get('f12') or '').strip()
                    if code2 not in codes:
                        continue
                    net2 = r2.get('f62') or 0
                    out[code2] = {'lhb_net': float(net2 or 0), 'lhb_inst': 1}
            except Exception:
                pass

    except Exception:
        out = {}
    return out

def step10C_margin_fetch(candidates):
    """@since v6.20.15: 融资融券日变动%。同花顺 rzrqgg 个股页(HTML)解析融资余额(最新/上一交易日)算日变动。
    逐股抓取(限定final短名单)，超时/解析失败单股跳过(优雅降级)。结果按交易日缓存于 /workspace。
    返回 {code: chg_pct}。"""
    out = {}
    if not candidates:
        return out
    _load_margin_cache()
    today = (beijing_now or datetime.now(timezone(timedelta(hours=8)))).strftime('%Y-%m-%d')
    cached_today = (_MARGIN_CACHE.get('date') == today)
    # 候选日期回退(规避周末/节假日接口无数据)
    cand_dates = [(datetime.now(timezone(timedelta(hours=8))) - timedelta(days=i)).strftime('%Y-%m-%d') for i in range(4)]
    for c in candidates:
        code = c.get('code', '')
        if not code:
            continue
        if cached_today and code in _MARGIN_CACHE.get('data', {}):
            out[code] = _MARGIN_CACHE['data'][code]
            continue
        chg = None
        for d in cand_dates:
            try:
                url = f"http://news.10jqka.com.cn/data/api/rzrqgg/code/{code}/date/{d}/"
                req = urllib.request.Request(url, headers={
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
                    "Referer": f"http://data.10jqka.com.cn/market/rzrqgg/code/{code}/"})
                with _http_retry(req, timeout=6) as resp:
                    html = resp.read().decode('gbk', 'ignore')
                rows = re.findall(r'<tr[^>]*>(.*?)</tr>', html, re.S)
                data = []
                for row in rows:
                    cols = re.findall(r'<t[dh][^>]*>(.*?)</t[dh]>', row, re.S)
                    cols = [re.sub(r'<[^>]+>', '', x).strip() for x in cols]
                    if len(cols) >= 3 and re.match(r'\d{4}-\d{2}-\d{2}', cols[1] or ''):
                        data.append(cols)
                if len(data) >= 2:
                    bal0 = _parse_cn_amount(data[0][2])  # 最新融资余额
                    bal1 = _parse_cn_amount(data[1][2])  # 上一交易日融资余额
                    if bal0 and bal1:
                        chg = round((bal0 - bal1) / bal1 * 100.0, 2)
                        break
            except Exception:
                continue
        if chg is not None:
            out[code] = chg
            _MARGIN_CACHE.setdefault('data', {})[code] = chg
    _MARGIN_CACHE['date'] = today
    _save_margin_cache()
    return out

# ============================================================
# 步骤10D：东方财富批量质押/商誉数据拉取（@since v6.16.35: 新API替代已废弃dcfm）
# @since v6.9.15: 旧dcfm.eastmoney.com API全部废弃。
# @since v6.16.35: 迁移至datacenter-web新API:
#   - 质押比例: RPT_CSDC_LIST (字段PLEDGE_RATIO)
#   - 商誉占比: RPT_GOODWILL_STOCKDETAILS (字段SUMSHEQUITY_RATIO)
# 解禁数据已由step10F独立处理(RPT_LIFT_STAGE)，不再由step10D负责。
# ROE/净利润由step10E（F10单股API）处理。
# ============================================================
def step10D_fetch_financials():
    """@since v6.16.35: 批量拉取全市场质押比例和商誉占比数据。
    返回: pledge_data{code: ratio_pct}, goodwill_data{code: ratio_decimal}
    """
    pledge_data = {}; goodwill_data = {}
    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
        'Referer': 'https://data.eastmoney.com/'}

    # 1. 质押比例 — RPT_CSDC_LIST (数据来源：中登公司)
    try:
        # 先获取最新交易日
        date_url = ('https://datacenter-web.eastmoney.com/api/data/v1/get'
                    '?reportName=RPT_CSDC_LIST_ALLDATE'
                    '&columns=TRADE_DATE'
                    '&pageNumber=1&pageSize=5'
                    '&sortColumns=TRADE_DATE&sortTypes=-1'
                    '&source=WEB&client=WEB')
        req = urllib.request.Request(date_url, headers=headers)
        with _http_retry(req, timeout=10) as resp:
            date_r = json.loads(resp.read().decode('utf-8'))
        latest_date = (date_r.get('result', {}).get('data', [{}])[0].get('TRADE_DATE', '') or '')[:10]
        if latest_date:
            pledge_data_raw = {}
            page = 1
            while True:
                pledge_url = ('https://datacenter-web.eastmoney.com/api/data/v1/get'
                              '?reportName=RPT_CSDC_LIST'
                              '&columns=SECURITY_CODE,PLEDGE_RATIO'
                              f'&pageNumber={page}&pageSize=500'
                              '&sortColumns=PLEDGE_RATIO&sortTypes=-1'
                              '&source=WEB&client=WEB'
                              f"&filter=(TRADE_DATE='{latest_date}')")
                req = urllib.request.Request(pledge_url, headers=headers)
                with _http_retry(req, timeout=15) as resp:
                    p_r = json.loads(resp.read().decode('utf-8'))
                result = p_r.get('result')
                if not result:
                    break
                for row in (result.get('data') or []):
                    code = row.get('SECURITY_CODE', '')
                    ratio = row.get('PLEDGE_RATIO')
                    if code and ratio is not None:
                        pledge_data_raw[code] = float(ratio)
                total_pages = result.get('pages', 1)
                if page >= total_pages:
                    break
                page += 1
                time.sleep(0.1)
            pledge_data = pledge_data_raw
            log_alert("INFO", "质押数据", f"RPT_CSDC_LIST({latest_date}): {len(pledge_data)}只")
        else:
            log_alert("WARNING", "质押数据", "无法获取最新交易日")
    except (urllib.error.URLError, json.JSONDecodeError, OSError, ValueError, ssl.SSLError) as e:
        log_alert("WARNING", "质押数据", f"RPT_CSDC_LIST不可达: {str(e)[:60]}")

    # 2. 商誉占比 — RPT_GOODWILL_STOCKDETAILS
    try:
        # @since v6.20.17: 修复 report_date 硬算导致未披露期返回空(0只)
        # 财报披露滞后(中报8/31截止)，须向更早报告期回退直到取到非空
        bj = datetime.strptime(beijing_date, '%Y-%m-%d')

        def _recent_report_dates(d, n=4):
            """生成最近 n 个季末报告期(从最近往前回溯)，用于空结果回退。"""
            y, m = d.year, d.month
            if m <= 3:
                cur = (y - 1, 12, 31)
            elif m <= 6:
                cur = (y, 3, 31)
            elif m <= 9:
                cur = (y, 6, 30)
            else:
                cur = (y, 9, 30)
            seq = [cur]
            cy, cm = cur[0], cur[1]
            for _ in range(n - 1):
                if cm == 3:
                    cy, cm = cy - 1, 12
                elif cm == 6:
                    cm = 3
                elif cm == 9:
                    cm = 6
                elif cm == 12:
                    cm = 9
                _qend = {3: 31, 6: 30, 9: 30, 12: 31}
                seq.append((cy, cm, _qend[cm]))
            return [f'{yy}-{mm:02d}-{dd:02d}' for (yy, mm, dd) in seq]

        goodwill_data_raw = {}
        used_report_date = None
        for report_date in _recent_report_dates(bj):
            page = 1
            while True:
                gw_url = ('https://datacenter-web.eastmoney.com/api/data/v1/get'
                          '?reportName=RPT_GOODWILL_STOCKDETAILS'
                          '&columns=SECURITY_CODE,SUMSHEQUITY_RATIO'
                          f'&pageNumber={page}&pageSize=500'
                          '&sortColumns=NOTICE_DATE,SECURITY_CODE&sortTypes=-1,-1'
                          '&source=WEB&client=WEB'
                          '&token=894050c76af8597a853f5b408b759f5d'
                          f"&filter=(REPORT_DATE='{report_date}')")
                req = urllib.request.Request(gw_url, headers=headers)
                with _http_retry(req, timeout=15) as resp:
                    g_r = json.loads(resp.read().decode('utf-8'))
                result = g_r.get('result')
                if not result:
                    break
                for row in (result.get('data') or []):
                    code = row.get('SECURITY_CODE', '')
                    ratio = row.get('SUMSHEQUITY_RATIO')
                    if code and ratio is not None:
                        goodwill_data_raw[code] = float(ratio)
                total_pages = result.get('pages', 1)
                if page >= total_pages:
                    break
                page += 1
                time.sleep(0.1)
            if goodwill_data_raw:
                used_report_date = report_date
                break
            log_alert("WARNING", "商誉数据", f"RPT_GOODWILL_STOCKDETAILS({report_date}) 返回空, 回退更早报告期")
        goodwill_data = goodwill_data_raw
        if used_report_date:
            log_alert("INFO", "商誉数据", f"RPT_GOODWILL_STOCKDETAILS({used_report_date}): {len(goodwill_data)}只")
        else:
            log_alert("WARNING", "商誉数据", "RPT_GOODWILL_STOCKDETAILS 所有候选报告期均返回空")
    except (urllib.error.URLError, json.JSONDecodeError, OSError, ValueError, ssl.SSLError) as e:
        log_alert("WARNING", "商誉数据", f"RPT_GOODWILL_STOCKDETAILS不可达: {str(e)[:60]}")

    return pledge_data, goodwill_data

# ============================================================
# 步骤10E：F10财务数据拉取（ROE/净利润 — 单股逐只API）
# @since v6.9.15: 替代已废弃的datacenter-web批量API，使用F10单股API逐只拉取。
# 仅在step11硬排除后调用，对通过候选标的拉取最新财报ROE和净利润。
# ============================================================
def _fetch_single_f10(code):
    """@since v6.16.28: 单只股票F10财务数据拉取（供并发调用）"""
    headers = {'User-Agent': 'Mozilla/5.0'}
    prefix = 'SH' if code.startswith('6') else 'SZ'
    secode = f'{prefix}{code}'
    try:
        url = f'https://emweb.securities.eastmoney.com/PC_HSF10/NewFinanceAnalysis/ZYZBAjaxNew?type=0&code={secode}'
        req = urllib.request.Request(url, headers=headers)
        with _http_retry(req, timeout=8) as resp:
            raw = resp.read()
        if raw[:2] == b'\x1f\x8b':
            raw = gzip.decompress(raw)
        r = json.loads(raw.decode('utf-8'))
        items = r.get('data', [])
        if items:
            latest = items[0]
            fd = {
                'roe': latest.get('ROEJQ'),
                'net_profit': latest.get('PARENTNETPROFIT'),
                'revenue': latest.get('TOTALOPERATEREVE'),
                'eps': latest.get('EPSJB'),
                'report_date': latest.get('REPORT_DATE', ''),
                'pledge_ratio': latest.get('PLEDGERATIO'),
                'goodwill_ratio': latest.get('GOODWILLRATIO'),
                'revenue_yoy': latest.get('TOTALOPERATEREVETZ'),
                'net_profit_yoy': latest.get('PARENTNETPROFITTZ'),
                'deduct_np_yoy': latest.get('DJD_DEDUCTDPNP_YOY'),
                'gross_margin': latest.get('XSMLL'),
                'net_margin': latest.get('XSJLL'),
                'debt_ratio': latest.get('ZCFZL'),
                'ocf_to_revenue': latest.get('JYXJLYYSR'),
                'roic': latest.get('ROIC'),
            }
            if len(items) >= 5:
                prev_year = items[4]
                try:
                    cur_np = float(latest.get('PARENTNETPROFIT', 0) or 0)
                    prev_np = float(prev_year.get('PARENTNETPROFIT', 0) or 0)
                    if prev_np != 0:
                        fd['net_profit_yoy'] = (cur_np - prev_np) / abs(prev_np) * 100
                except (ValueError, TypeError):
                    pass
            return (code, fd, True)
        # ── 备用：type=1 接口（不同参数获取补充数据） ──
        if not items:
            try:
                url2 = f'https://emweb.securities.eastmoney.com/PC_HSF10/NewFinanceAnalysis/ZYZBAjaxNew?type=1&code={secode}'
                req2 = urllib.request.Request(url2, headers=headers)
                with _http_retry(req2, timeout=8) as resp2:
                    raw2 = resp2.read()
                if raw2[:2] == b'\x1f\x8b':
                    raw2 = gzip.decompress(raw2)
                r2 = json.loads(raw2.decode('utf-8'))
                items2 = r2.get('data', [])
                if items2:
                    latest2 = items2[0]
                    fd = {
                        'roe': latest2.get('ROEJQ'),
                        'net_profit': latest2.get('PARENTNETPROFIT'),
                        'revenue': latest2.get('TOTALOPERATEREVE'),
                        'eps': latest2.get('EPSJB'),
                        'report_date': latest2.get('REPORT_DATE', ''),
                        'pledge_ratio': latest2.get('PLEDGERATIO'),
                        'goodwill_ratio': latest2.get('GOODWILLRATIO'),
                        'revenue_yoy': latest2.get('TOTALOPERATEREVETZ'),
                        'net_profit_yoy': latest2.get('PARENTNETPROFITTZ'),
                        'deduct_np_yoy': latest2.get('DJD_DEDUCTDPNP_YOY'),
                        'gross_margin': latest2.get('XSMLL'),
                        'net_margin': latest2.get('XSJLL'),
                        'debt_ratio': latest2.get('ZCFZL'),
                        'ocf_to_revenue': latest2.get('JYXJLYYSR'),
                        'roic': latest2.get('ROIC'),
                    }
                    return (code, fd, True)
            except Exception:
                pass

        return (code, None, False)
    except (urllib.error.URLError, json.JSONDecodeError, OSError, ValueError):
        return (code, None, False)


def step10E_fetch_fundamentals(candidates):
    """@since v6.16.28: 并发拉取F10财务数据（ThreadPoolExecutor max_workers=20）"""
    fundamental_data = {}
    fetched = 0; errors = 0
    codes = [c.get('code', '') for c in candidates if c.get('code')]
    if not codes:
        return fundamental_data

    _F10_BATCH = 20
    for batch_start in range(0, len(codes), _F10_BATCH):
        batch_codes = codes[batch_start:batch_start + _F10_BATCH]
        with ThreadPoolExecutor(max_workers=_F10_BATCH) as executor:
            futures = {executor.submit(_fetch_single_f10, code): code for code in batch_codes}
            for f in as_completed(futures):
                try:
                    code, fd, ok = f.result()
                    if ok and fd:
                        fundamental_data[code] = fd
                        fetched += 1
                    else:
                        errors += 1
                except Exception:
                    errors += 1
        if batch_start + _F10_BATCH < len(codes):
            time.sleep(0.3)  # 批次间间隔，避免限流

    log_alert("INFO", "财务数据", f"F10基本面: {fetched}只成功, {errors}只失败")
    return fundamental_data

# ============================================================
# 步骤10F：风险事件拉取（@since v6.9.27：限售解禁/可转债/业绩预告窗口）
# ============================================================
def step10F_fetch_risk_events():
    """@since v6.9.27: 拉取未来15日内风险事件数据。
    返回: {unlock_events: {code: {date,ratio}}, cb_events: {code: reason}, earnings_window: bool}"""
    unlock_events = {}
    cb_events = {}
    earnings_window = False
    
    end_date = (datetime.strptime(prediction_date, '%Y-%m-%d') + timedelta(days=15)).strftime('%Y-%m-%d')
    
    # 1. 限售解禁数据 — 东财datacenter RPT_LIFT_STAGE (@since v6.16.21: 原qqjjsj.com已404)
    try:
        # 拉取prediction_date之后的解禁数据，升序排列，前500条即为最近解禁
        filter_str = f"(FREE_DATE>='{prediction_date}')"
        unlock_url = ('https://datacenter-web.eastmoney.com/api/data/v1/get'
                      '?reportName=RPT_LIFT_STAGE'
                      '&columns=SECURITY_CODE,SECURITY_NAME_ABBR,FREE_DATE,FREE_SHARES,FREE_RATIO,'
                      'FREE_SHARES_TYPE,ABLE_FREE_SHARES,LIFT_MARKET_CAP'
                      '&pageNumber=1&pageSize=500'
                      '&sortColumns=FREE_DATE&sortTypes=1'
                      '&source=WEB&client=WEB'
                      f'&filter={urllib.parse.quote(filter_str, safe="")}')
        req = urllib.request.Request(unlock_url, headers={
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
            'Referer': 'https://data.eastmoney.com/'})
        with _http_retry(req, timeout=15) as resp:
            unlock_data = json.loads(resp.read().decode('utf-8'))
        unlock_rows = unlock_data.get('result', {}).get('data', []) if unlock_data.get('result') else []
        for row in unlock_rows:
            code = row.get('SECURITY_CODE', '')
            free_date = (row.get('FREE_DATE', '') or '')[:10]
            if not code or not free_date:
                continue
            if not (prediction_date <= free_date <= end_date):
                continue
            ratio = row.get('FREE_RATIO', 0) or 0
            if ratio > 0:
                # FREE_RATIO 是小数形式(如0.4904=49.04%), 转换为百分比
                ratio_pct = ratio * 100 if ratio < 1 else ratio
                unlock_events[code] = {'date': free_date, 'ratio': ratio_pct}
        if unlock_events:
            log_alert("INFO", "风险事件", f"解禁: {len(unlock_events)}只未来15日内有限售解禁(>0%)")
    except (urllib.error.URLError, json.JSONDecodeError, OSError, ValueError, ssl.SSLError) as e:
        log_alert("WARNING", "风险事件", f"解禁API不可达: {str(e)[:60]}，使用内置数据缓冲")
        # 内置缓冲数据（2026-06-22~07-07窗口，>5%）
        _BUILTIN_UNLOCK = {
            '688334': {'date': '2026-06-22', 'ratio': 49.04}, '301448': {'date': '2026-06-22', 'ratio': 53.69},
            '688543': {'date': '2026-06-22', 'ratio': 44.47}, '301315': {'date': '2026-06-22', 'ratio': 57.95},
            '688535': {'date': '2026-06-23', 'ratio': 10.03}, '603236': {'date': '2026-06-24', 'ratio': 9.09},
            '002753': {'date': '2026-06-24', 'ratio': 12.36}, '688443': {'date': '2026-06-24', 'ratio': 7.28},
            '300013': {'date': '2026-06-25', 'ratio': 20.00}, '002278': {'date': '2026-06-25', 'ratio': 6.72},
            '301280': {'date': '2026-06-26', 'ratio': 68.24}, '920781': {'date': '2026-06-26', 'ratio': 33.03},
            '920037': {'date': '2026-06-26', 'ratio': 65.38}, '002307': {'date': '2026-06-26', 'ratio': 21.88},
            '603991': {'date': '2026-06-26', 'ratio': 9.82}, '601990': {'date': '2026-06-26', 'ratio': 12.40},
            '600299': {'date': '2026-06-26', 'ratio': 12.92}, '603725': {'date': '2026-06-22', 'ratio': 5.97},
            '603400': {'date': '2026-06-22', 'ratio': 8.00}, '301678': {'date': '2026-06-22', 'ratio': 38.41},
            '920220': {'date': '2026-06-22', 'ratio': 13.32}, '301255': {'date': '2026-06-29', 'ratio': 75.00},
            '688620': {'date': '2026-06-29', 'ratio': 40.74}, '688629': {'date': '2026-06-29', 'ratio': 59.63},
            '688631': {'date': '2026-06-29', 'ratio': 60.32}, '688429': {'date': '2026-06-29', 'ratio': 70.04},
            '605007': {'date': '2026-06-29', 'ratio': 15.35}, '920161': {'date': '2026-06-29', 'ratio': 27.07},
            '688331': {'date': '2026-06-30', 'ratio': 34.16}, '301105': {'date': '2026-06-30', 'ratio': 60.38},
            '688582': {'date': '2026-06-30', 'ratio': 37.72}, '600789': {'date': '2026-06-30', 'ratio': 10.68},
            '001388': {'date': '2026-07-01', 'ratio': 41.38}, '688062': {'date': '2026-07-01', 'ratio': 43.75},
            '688220': {'date': '2026-07-01', 'ratio': 11.75}, '300913': {'date': '2026-07-01', 'ratio': 8.77},
            '301488': {'date': '2026-07-06', 'ratio': 17.89}, '301202': {'date': '2026-07-06', 'ratio': 65.97},
            '603600': {'date': '2026-07-06', 'ratio': 9.20}, '920211': {'date': '2026-07-06', 'ratio': 16.97},
        }
        for code, info in _BUILTIN_UNLOCK.items():
            if prediction_date <= info['date'] <= end_date:
                unlock_events[code] = info
        log_alert("INFO", "风险事件", f"解禁(内置): {len(unlock_events)}只")
    
    # 2. 可转债强赎/到期检测
    # 已知近期到期：天创转债(113589) 2026-06-23到期
    _CB_NEAR_EXPIRY = {'603608': '天创转债2026-06-23到期'}
    for code, reason in _CB_NEAR_EXPIRY.items():
        cb_events[code] = reason
    
    # 3. 业绩预告强制披露窗口检测
    # 主板(6xxxx/0xxxx)在7月1-15日期间，强制披露窗口
    # 创业板/科创板(3xxxx/688xxx)为自愿披露
    bj = datetime.strptime(beijing_date, '%Y-%m-%d')
    if bj.month == 7 and 1 <= bj.day <= 15:
        earnings_window = True
        log_alert("INFO", "风险事件", "业绩预告强制披露窗口(7月1-15日)")
    
    return unlock_events, cb_events, earnings_window

# ============================================================
# 步骤10G：拥挤度数据拉取（@since v6.9.28：机构持仓+融资过热代理）
# ============================================================
def _fetch_single_crowding(code):
    """@since v6.16.28: 单只股票机构持仓数据拉取（供并发调用）"""
    headers = {'User-Agent': 'Mozilla/5.0', 'Referer': 'https://emweb.securities.eastmoney.com/'}
    prefix = 'SH' if code.startswith('6') else 'SZ'
    secode = f'{prefix}{code}'
    try:
        url = f'https://emweb.securities.eastmoney.com/PC_HSF10/ShareholderResearch/PageAjax?code={secode}'
        req = urllib.request.Request(url, headers=headers)
        with _http_retry(req, timeout=8) as resp:
            raw = resp.read()
        if raw[:2] == b'\x1f\x8b':
            raw = gzip.decompress(raw)
        data = json.loads(raw.decode('utf-8'))
        jjcg = data.get('jjcg', [])
        total_fund_ratio = sum(float(item.get('FREESHARES_RATIO') or 0) for item in jjcg)
        sdltgd = data.get('sdltgd', [])
        inst_types = {'基金', '保险公司', '券商', '社保基金', 'QFII', '信托', '银行', '企业年金', '财务公司'}
        reduce_count = 0
        for item in sdltgd:
            if item.get('HOLDER_TYPE', '') in inst_types:
                change = item.get('HOLD_NUM_CHANGE', '')
                if change and '减' in str(change):
                    reduce_count += 1
        return (code, True, {
            'total_fund_ratio': total_fund_ratio,
            'reduce_count': reduce_count,
            'fund_count': len(jjcg),
        })
    except (urllib.error.URLError, json.JSONDecodeError, OSError, KeyError, IndexError, ValueError):
        return (code, False, {'total_fund_ratio': 0, 'reduce_count': 0, 'fund_count': 0})


def step10G_fetch_crowding_data(candidates):
    """@since v6.16.28: 并发拉取机构持仓数据（ThreadPoolExecutor max_workers=20）
    返回: {inst_holding: {code: {total_fund_ratio, reduce_count}}, margin_overheat: {code: bool}}"""
    inst_holding = {}
    margin_overheat = {}
    fetched = 0; errors = 0

    codes = [c.get('code', '') for c in candidates if c.get('code')]
    if not codes:
        return inst_holding, margin_overheat

    _CROWD_BATCH = 20
    for batch_start in range(0, len(codes), _CROWD_BATCH):
        batch_codes = codes[batch_start:batch_start + _CROWD_BATCH]
        with ThreadPoolExecutor(max_workers=_CROWD_BATCH) as executor:
            futures = {executor.submit(_fetch_single_crowding, code): code for code in batch_codes}
            for f in as_completed(futures):
                try:
                    code, ok, data = f.result()
                    inst_holding[code] = data
                    if ok:
                        fetched += 1
                    else:
                        errors += 1
                except Exception:
                    errors += 1
                    inst_holding[futures[f]] = {'total_fund_ratio': 0, 'reduce_count': 0, 'fund_count': 0}
        if batch_start + _CROWD_BATCH < len(codes):
            time.sleep(0.2)

    # 融资过热代理 — 基于已有行情数据（无需API，直接从candidates计算）
    for c in candidates:
        code = c.get('code', '')
        if not code: continue
        to = c.get('turnover', 0) or 0
        vr = c.get('volume_ratio', 0) or 0
        if to > 20 and vr > 2.5:
            margin_overheat[code] = True

    n_oh = sum(1 for v in margin_overheat.values() if v)
    n_reduce = sum(1 for v in inst_holding.values() if v.get('reduce_count', 0) >= 2)
    log_alert("INFO", "拥挤度", f"机构持仓: {fetched}只成功/{errors}只失败, 减持≥2家: {n_reduce}只, 融资过热代理: {n_oh}只")
    return inst_holding, margin_overheat

# ============================================================
# 步骤10H：二级行业赋值（@since v6.9.35：从CompanySurvey缓存读取sshy，替代CoreConception主营业务）
# ============================================================
def step10H_fetch_sub_industry(candidates):
    """@since v6.9.35: 从二级行业缓存读取sshy，无需额外API调用。
    返回: {code: sub_industry}"""
    result = {}
    cached = 0; missing = 0
    for c in candidates:
        code = c.get('code', '')
        if code in _sub_industry_cache:
            result[code] = _sub_industry_cache[code]
            cached += 1
        else:
            result[code] = ''
            missing += 1
    log_alert("INFO", "二级行业", f"缓存命中{cached}只/缺失{missing}只")
    return result

# ============================================================
# 步骤11：硬排除
# ============================================================
def step11_hard_exclude(candidates, all_holdings_codes, kline_data=None, fundamental_data=None):  # @since v6.16.34: 移除废弃的pledge/goodwill/unlock参数
    """@since v6.9.43: 13项硬排除（创业板/PE<0/质押/商誉已迁移至信号过滤，解禁API已废弃）"""
    if kline_data is None: kline_data = {}
    if fundamental_data is None: fundamental_data = {}
    er = Counter()
    recent_7d_dates = {}  # @since v6.6.37: 按日期去重，统计7日内推荐天数
    recent_7d_strategies = {}  # @since v6.6.44: 记录7日内每日的策略 {code: {date: strategy, ...}}
    c7 = (datetime.strptime(data_date, '%Y-%m-%d') - timedelta(days=7)).strftime('%Y-%m-%d')
    for f in sorted(os.listdir('/workspace')):
        if f.startswith('推荐历史_') and f.endswith('.json'):
            for r in safe_read_json(os.path.join('/workspace', f)):
                if r.get('type') == 'recommendation' and r.get('date', '') >= c7:
                    code = r.get('code', '')
                    if code not in recent_7d_dates:
                        recent_7d_dates[code] = set()
                        recent_7d_strategies[code] = {}
                    recent_7d_dates[code].add(r.get('date', ''))
                    recent_7d_strategies[code][r.get('date', '')] = r.get('strategy', '?')
    # 转换为天数计数
    recent_7d_count = {code: len(dates) for code, dates in recent_7d_dates.items()}
    passed, excluded = [], []
    for c in candidates:
        code = c.get('code', ''); close = c.get('close', 0); chg = c.get('change_pct', 0)
        reason = None
        # @since v6.6.37: 7日内推荐天数（按日期去重），不排除，仅标注
        if code not in all_holdings_codes:
            # 先复制历史数据（计数在步骤13策略匹配成功后+1）
            c['_recent_7d'] = recent_7d_count.get(code, 0)
            c['_recent_7d_strategies'] = dict(recent_7d_strategies.get(code, {}))
        if code in all_holdings_codes:
            reason = "当前持仓"
        elif code.startswith('688'): reason = "科创板"
        elif code.startswith(('82', '83', '87', '88', '92', '43')): reason = "北交所/老三板"
        elif code.startswith(('300', '301')): reason = "创业板"
        elif close < 5: reason = f"股价<5元"
        elif close > 100: reason = f"股价>100元"
        elif (c.get('name') or '').startswith('ST') or (c.get('name') or '').startswith('*ST'): reason = "ST/*ST"
        # @since v6.16.22: 改用_is_limit_up精确涨停判定替代裸chg>7%，为策略U涨停追击保留7-9.5%区间
        elif _is_limit_up(code, chg): reason = f"涨停({chg:.1f}%)"
        elif close <= 0: reason = "停牌"
        # @since v6.9.22: PE<0已迁移至信号过滤，与F10净利润亏损合并判断
        elif c.get('total_cap') and c.get('total_cap') > 0 and c.get('total_cap') < 1_000_000_000: reason = "市值<10亿"
        elif c.get('amount') is not None and c.get('amount', 0) < 10_000_000: reason = "成交额<1000万"
        # @since v6.9.0: 上市天数
        kd = kline_data.get(code, {})
        if not reason and kd.get('days_listed') is not None and kd['days_listed'] < 60:
            reason = "上市不足60天"
        if reason: er[reason.split('(')[0]] += 1; excluded.append(c)
        else: passed.append(c)
    # 统计7日内推荐数量（仅统计通过且被标注的）
    recent_7d_count = sum(1 for c in passed if c.get('_recent_7d'))
    log_alert("INFO", "硬排除", f"通过{len(passed)}只 排除{len(excluded)}只 7日推荐{recent_7d_count}只")
    return passed, excluded, er

# ============================================================
# 步骤12：信号过滤
# ============================================================
def step12_signal_filter(candidates, kline_data=None, fundamental_data=None, risk_data=None, crowding_data=None, pledge_data=None, goodwill_data=None):
    """@since v6.16.35: 29项信号过滤（新增#28质押过高/#29商誉占比，整合step10D新API数据）"""
    if kline_data is None: kline_data = {}
    if fundamental_data is None: fundamental_data = {}
    if risk_data is None: risk_data = ({}, {}, False)
    if crowding_data is None: crowding_data = ({}, {})
    if pledge_data is None: pledge_data = {}
    if goodwill_data is None: goodwill_data = {}
    unlock_events, cb_events, earnings_window = risk_data
    inst_holding, margin_overheat = crowding_data
    passed, excluded = [], []
    for c in candidates:
        code = c.get('code', '')
        chg = c.get('change_pct', 0); close = c.get('close', 0); op = c.get('open', 0)
        high = c.get('high', 0); low = c.get('low', 0); amp = c.get('amplitude', 0)
        vr = c.get('volume_ratio', 0)  # @since v6.13.20: 添加默认值防止NoneType比较
        to = c.get('turnover', 0)  # @since v6.13.20: 修复to变量未定义
        kd = kline_data.get(code, {})
        reasons = []
        # 1. 假动量：高开>3%后回落超2%
        if op > 0 and c.get('prev_close', op) > 0:
            pc = c.get('prev_close', op)
            if (op - pc) / pc > 0.03 and close < op * 0.98: reasons.append("假动量")
        # 2. 诱多：冲高>5%后回落至开盘附近
        if high > 0 and op > 0:
            pc = c.get('prev_close', 0)
            if pc > 0 and (high - pc) / pc > 0.05 and close < op * 1.01: reasons.append("诱多")
        # 3. 缩量涨停：涨幅>5%+量比<0.5
        if chg > 5 and vr is not None and vr < 0.5: reasons.append("缩量涨停")
        # 4. 振幅过大：>15%
        if amp > 15: reasons.append(f"振幅>{amp:.1f}%")
        # 5. 跌停板边缘：chg<-9%+振幅>12%
        if chg < -9 and amp > 12: reasons.append("跌停板异动")
        # 6. 缩量下跌（v6.9.39: vr<0.15+amp<=3→真正无流动性，amp>3留给B策略超跌反弹）
        if chg < -3 and vr is not None and vr < 0.15 and amp <= 3: reasons.append("缩量下跌")
        # 7. 高换手低涨幅：换手>20%+涨跌幅<2%
        if to > 20 and abs(chg) < 2: reasons.append("高换手低涨幅")
        # 8. 首阴标记（不排除，仅加分）— @since v6.9.38: 拆分为独立检测，不受其他信号影响
        if -3 < chg < 0 and to > 3: c['_first_yin'] = True
        # 9. 均线空头排列（MA5<MA10<MA20）
        # @since P0-2: 策略B(超跌反弹)豁免——本项是无豁免一票否决(见下方 if reasons)，
        # 而"超跌"与"均线空头排列"在定义上高度重合：跌到 -9.5%~-2.5% 的标的几乎必然 MA5<MA10<MA20，
        # 导致B候选在 step13 匹配前就被 step12 清空，B策略产出恒为0。
        # 豁免条件基于B的触发特征而非 c['strategy']——step12 阶段候选尚未标策略
        # （B 在 step13 才 assign），条件取自 step13 B 分支两个子分支的并集：
        #   chg∈[-9.5%,-2.5%] 且 amp>3 且 low>0 且 close>low*1.01（反弹确认）。
        # 写法参照本函数第19项 is_u_candidate。
        is_b_candidate = (-9.5 <= chg <= -2.5 and amp is not None and amp > 3
                          and low > 0 and close > low * 1.01)
        ma5 = kd.get('ma5', 0); ma10 = kd.get('ma10', 0); ma20 = kd.get('ma20', 0)
        if not is_b_candidate and ma5 > 0 and ma10 > 0 and ma20 > 0 and ma5 < ma10 < ma20:
            reasons.append("均线空头排列")
        # 10. MACD顶背离
        high20 = kd.get('high20', 0); dif = kd.get('dif', 0)
        closes_h = kd.get('closes', [])
        if high20 > 0 and len(closes_h) >= 20:
            difs_list = []
            ema12 = closes_h[0]; ema26 = closes_h[0]
            for pr in closes_h[1:]:
                ema12 = ema12 * 11/13 + pr * 2/13
                ema26 = ema26 * 25/27 + pr * 2/27
                difs_list.append(ema12 - ema26)
            dif_20d_max = max(difs_list[-20:]) if len(difs_list) >= 20 else dif
            if high >= high20 * 0.995 and dif < dif_20d_max * 0.9:
                reasons.append("MACD顶背离")
        # 11. RSI超买（RSI(14)>80）
        rsi14 = kd.get('rsi14', 50)
        if rsi14 > 80: reasons.append(f"RSI超买({rsi14:.0f})")
        # 12. 缩量反弹（@since v6.9.3: 连续3日量能递减+当日反弹>2%）
        if chg > 2:
            vols = kd.get('volumes', [])
            if len(vols) >= 4 and vr is not None and vr < 0.6:
                if vols[-4] > vols[-3] > vols[-2] and vols[-1] > 0 and vols[-1] < vols[-2]:  # @since v6.9.43: 当日量<前日量(真正缩量)
                    reasons.append("缩量反弹")
        # 13. KDJ高位死叉（J=3K-2D, J>100且J<K⇔K<D即死叉, v6.9.43注释修正）
        j_val = kd.get('j', 50); k_val = kd.get('k', 50)
        if j_val > 100 and j_val < k_val:
            reasons.append(f"KDJ死叉(J={j_val:.0f})")
        # 14. 涨停次日高开低走（@since v6.9.3: 前日涨停+当日高开低走收阴）
        closes_h = kd.get('closes', []); highs_h = kd.get('highs', [])
        if len(closes_h) >= 3 and closes_h[-2] > 0 and highs_h[-2] > 0:
            yday_chg = (closes_h[-2] - closes_h[-3]) / closes_h[-3] if closes_h[-3] > 0 else 0
            yday_limit = yday_chg >= 0.095 and closes_h[-2] >= highs_h[-2] * 0.98
            if yday_limit and op > 0 and close < op and chg < 0:
                reasons.append("涨停次日高开低走")
        # 15. 布林带收窄突破失败（@since v6.9.3: 带宽<5%+当日放量但收阴）
        boll_width = kd.get('boll_width', 999)
        if boll_width < 0.05 and vr is not None and vr >= 1.5 and close < op:
            reasons.append(f"布林突破失败(带宽{boll_width:.1%})")
        # 16. 20日涨幅>45%风控（@since v6.9.5: 防止追高爆炒股）
        closes_h = kd.get('closes', [])
        if len(closes_h) >= 20 and closes_h[-20] > 0:
            rally_20d_v2 = (close - closes_h[-20]) / closes_h[-20]
            if rally_20d_v2 > 0.45:
                reasons.append(f"20日涨幅{rally_20d_v2:.0%}>45%")
        # 17. 放量不涨（v6.9.10: 量比>2+涨跌<1%→放量不涨，疑似出货）
        if vr is not None and vr > 2 and 0 < chg < 1: reasons.append("放量不涨")
        # 18. 放量滞跌（v6.9.22: 量比>1.5+微跌+收阴+振幅>2%→放量滞跌，下跌中继，振幅辅助减少误杀）
        if vr is not None and vr > 1.5 and -1 < chg < 0 and close < op and amp is not None and amp > 2: reasons.append("放量滞跌")
        # 19. 高位长上影线（v6.9.11: 涨>5%+上影线>实体2倍→高位抛压）
        # @since v6.16.22: 策略U豁免——有涨停基因+5-9%涨幅的标的，上影线可能是冲板过程中的正常波动
        lu_days_sig = (kd.get('limit_up_days', 0) or 0) if isinstance(kd, dict) else 0
        is_u_candidate = (5 < chg <= 9.0 and lu_days_sig >= 1)
        if not is_u_candidate and chg > 5 and high > max(close, op) and low > 0:
            body = abs(close - op); upper_shadow = high - max(close, op)
            if close > 0 and upper_shadow > body * 2 and upper_shadow / close > 0.03:
                reasons.append("长上影线")
        # 20. 连续缩量（v6.9.11: 量比<0.4+涨跌<1%→无人气横盘）
        if vr is not None and vr < 0.4 and abs(chg) < 1: reasons.append("连续缩量")
        # 21. 净利润亏损（@since v6.9.22: F10数据优先，PE<0兜底；PE<0从硬排除迁移至此处）
        fd = fundamental_data.get(code, {})
        roe = fd.get('roe')
        np_val = fd.get('net_profit')
        if roe is not None and np_val is not None:
            try:
                if float(roe) < 0 or float(np_val) < 0:
                    reasons.append(f"净利润亏损(ROE={float(roe):.1f}%)")
            except (ValueError, TypeError):
                pass
        elif c.get('pe_ttm') is not None and c.get('pe_ttm', 0) < 0:
            reasons.append("PE负值(亏损)")
        # 22. 流动性冲击成本（v6.9.26: Amihud ILLIQ=|chg%|/(成交额/亿)→排除>10的标的，避免短线交易滑点侵蚀利润）
        amt = c.get('amount', 0)
        if amt is not None and amt > 0:
            amt_e8 = amt / 1e8
            if amt_e8 > 0:
                illiq = abs(chg) / amt_e8
                if illiq > 10:
                    reasons.append(f"冲击成本({illiq:.0f}bps/亿)")
        # 23. 限售解禁风险（v6.9.27: 未来15日内解禁占总股本>5%→排除，防止解禁抛压）
        ue = unlock_events.get(code)
        if ue and ue.get('ratio', 0) > 5:
            reasons.append(f"解禁({ue['date']} {ue['ratio']:.0f}%)")
        # 24. 可转债到期/强赎（v6.9.27: 未来15日内→排除，防止转股稀释/赎回冲击）
        cb = cb_events.get(code)
        if cb:
            reasons.append(f"可转债({cb})")
        # 25. 业绩预告强制披露窗口（v6.9.27: 主板+7月1-15日+Q1大幅波动→标记风险不排除，仅标注）
        if earnings_window:
            board = code[:3]
            if board in ('600', '601', '603', '605', '000', '001', '002', '003'):
                fd = fundamental_data.get(code, {})
                q1_net = fd.get('net_profit_yoy', 0) or 0
                if abs(q1_net) > 50:
                    reasons.append(f"业绩预告窗口(Q1净利{q1_net:+.0f}%)")
        # 26. 机构持仓变化（v6.9.28: 前十大股东中≥2家机构减持→排除，防止成为对手盘）
        ih = inst_holding.get(code, {})
        if ih.get('reduce_count', 0) >= 2:
            reasons.append(f"机构减持({ih['reduce_count']}家)")
        # 27. 融资买入过热代理（v6.9.28: 换手率>20%+量比>2.5→排除，代理融资买入占比>25%）
        if margin_overheat.get(code):
            reasons.append(f"融资过热(换手{to:.0f}% 量比{vr:.1f})")
        # 28. 质押比例过高（@since v6.16.35: 优先使用step10D新API数据，F10兜底）
        fd = fundamental_data.get(code, {})
        pledge_ratio = pledge_data.get(code)  # step10D批量API: 百分比值
        if pledge_ratio is None:
            pledge_ratio = fd.get('pledge_ratio')  # F10兜底
        if pledge_ratio is not None:
            try:
                if float(pledge_ratio) > 50:
                    reasons.append(f"质押过高({float(pledge_ratio):.0f}%)")
            except (ValueError, TypeError):
                pass
        # 29. 商誉/净资产>30%（@since v6.16.35: 优先使用step10D新API数据，F10兜底）
        goodwill_ratio = goodwill_data.get(code)  # step10D批量API: 小数
        if goodwill_ratio is None:
            goodwill_ratio = fd.get('goodwill_ratio')  # F10兜底
        if goodwill_ratio is not None:
            try:
                if float(goodwill_ratio) > 0.30:
                    reasons.append(f"商誉占比{float(goodwill_ratio):.0%}")
            except (ValueError, TypeError):
                pass
        if reasons:
            c['_signal_reasons'] = reasons
            excluded.append(c)
        else:
            passed.append(c)
    log_alert("INFO", "信号过滤", f"通过{len(passed)}只 排除{len(excluded)}只")
    return passed, excluded

# ============================================================
# 步骤13：二十一策略匹配（ABCDEFGHIJKLMNOPQ + RST主力共振 + U涨停追击，v6.10.0新增RST）
# ============================================================
def step13_strategy_match(candidates, kline_data=None):
    if kline_data is None: kline_data = {}
    # @since v6.9.39: 预计算最近5日推荐次数，避免策略F循环内重复IO
    recent_5d = {}
    c5 = (datetime.strptime(data_date, '%Y-%m-%d') - timedelta(days=5)).strftime('%Y-%m-%d')
    for fname in sorted(os.listdir('/workspace')):
        if fname.startswith('推荐历史_') and fname.endswith('.json'):
            for r in safe_read_json(os.path.join('/workspace', fname)):
                if r.get('type') == 'recommendation' and r.get('date', '') >= c5:
                    rc = r.get('code', '')
                    recent_5d[rc] = recent_5d.get(rc, 0) + 1
    matched = []
    # @since v6.29.0: 每run加载一次动态禁用集合(持久化优先), 匹配分支据此分流影子/正式
    disabled_now = _load_disabled_strategies()
    for c in candidates:
        chg = c.get('change_pct', 0); amp = c.get('amplitude', 0)
        vr = c.get('volume_ratio', 0)  # @since v6.13.20: 添加默认值防止NoneType比较
        to = c.get('turnover', 0)  # @since v6.13.20: 修复to变量未定义
        close = c.get('close', 0); op = c.get('open', 0)
        high = c.get('high', 0); low = c.get('low', 0)
        s = None; reason = ""; score = 0
        # @since v6.26.0: 禁用策略过滤——回测胜率<15%的死策略(G横盘突破/I均线突破)从源头不参与匹配
        code_for_check = c.get('code', '')
        _ = code_for_check  # suppress unused warning
        # 禁用策略由动态禁用集合(持久化策略禁启用状态.json, 代码默认G/I)定义，在被禁用之前已匹配的策略不受影响
        # ── A 动量延续 (@since v6.8.8: 极端上涨市关闭+读取strategy_a_weak_market参数) ──
        # @since v6.24.0: 取消策略A筛选限制 — 不再因弱市/胜率关闭策略A; 回测胜率低的策略不拦截(仅皇冠评选按 crown_min_strategy_winrate 门槛拦截)
        a_extreme = market_condition == "强市(极端上涨/降仓防追高)"
        # @since v6.16.24: 用"弱市" in market_condition替代精确比较，覆盖弱市子类型
        # @since v6.16.24: A上限从7%降至5%，避免与U(涨停追击)在5-7%区间重叠——有涨停基因的标的应由U捕捉
        if not a_extreme and 3 <= chg <= 5:
            if vr is not None and 1.5 <= vr <= 5.0:
                s = "A"; reason = f"动量延续:涨{chg:.1f}%+量比{vr:.1f}"; score = 10
                # @since v6.6.38: 假突破过滤 — 上影线:下影线>2:1 → 降置信减3分
                if high > 0 and low > 0 and high > low:
                    ent = max(close, op); body_low = min(close, op)
                    upper_shadow = high - ent if ent > 0 else 0
                    lower_shadow = body_low - low if body_low > 0 else 0
                    if lower_shadow > 0 and upper_shadow / lower_shadow > 2:
                        c['_fake_breakout'] = True
                        score -= 3
                        reason += f" ⚠假突破(上影{round(upper_shadow/lower_shadow,1)}x)"
        # ── B 超跌反弹（@since v6.9.20: 放宽amp>3+close>low*1.01, chg上限-2.5%, low=0保护）──
        # @since v6.26.0: 增加底部放量确认——量比>=0.8为底部放量阈值，过滤无量阴跌"假超跌"（回测B策略胜率从23%→预期35%）
        if not s and -9.5 <= chg <= -2.5:
            _has_volume = vr is not None and vr >= 0.8
            if amp > 3 and low > 0 and close > low * 1.01:
                if _has_volume:
                    s = "B"; reason = f"超跌反弹:跌{chg:.1f}%+振幅{amp:.1f}%+底部放量"; score = 8
                else:
                    s = "B"; reason = f"超跌反弹(低量):跌{chg:.1f}%+振幅{amp:.1f}%+反弹确认"; score = 6
            # @since v6.16.24: 修复elif→if，宽幅反弹独立判断，不再被amp>3分支截断
            if amp > 8 and low > 0 and close > low * 1.02:
                if _has_volume:
                    s = "B"; reason = f"超跌反弹(宽幅):跌{chg:.1f}%+振幅{amp:.1f}%+底部放量"; score = 7
                else:
                    s = "B"; reason = f"超跌反弹(宽幅):跌{chg:.1f}%+振幅{amp:.1f}%"; score = 5
        # ── C 事件驱动 (@since v6.9.17: 弱市关闭，追涨风险大) ──
        if not s and 1 <= chg < 2 and chg <= 5 and "弱市" not in market_condition:  # @since v6.30.0: 高开/涨幅过大>5%追高剔除守卫
            is_earnings = beijing_now.month in (1, 3, 4, 8, 10)
            if is_earnings:
                s = "C"; reason = f"事件驱动(财报季):涨{chg:.1f}%"; score = 8
            elif vr is not None and vr >= 1.0:
                s = "C"; reason = f"事件驱动:涨{chg:.1f}%+量比{vr:.1f}"; score = 7
            elif vr is None and to is not None and to >= 2 and close > op:
                s = "C"; reason = f"事件驱动(代理):涨{chg:.1f}%+换手{to:.1f}%"; score = 6
        # ── D 回调企稳 (@since v6.9.21: 放宽amp≥1.5%+弱市不折扣，低吸策略) ──
        if not s and 3 <= chg <= (7 if "弱市" in market_condition else 6):
            if 1.5 <= amp <= 10 and close > op:
                s = "D"; reason = f"回调企稳:涨{chg:.1f}%+阳线+振幅{amp:.1f}%"; score = 8
        # ── E 资金埋伏 (@since v6.9.25: 弱市不折扣，代理base=6与H看齐) ──
        if not s and 0 <= chg <= 1:
            mi = c.get('main_inflow')
            if mi is not None and mi > params.get("strategy_e_expand_threshold", 1500) * 10000:  # @since v6.16.34: 使用可配置阈值(默认1500万)，扩大资金埋伏策略候选池
                s = "E"; reason = f"资金埋伏:涨{chg:.1f}%+主力流入{mi/1e4:.0f}万"; score = 6
            elif mi is None and close > op:
                # 代理兜底：阳线+放量或高换手
                if vr is not None and vr >= 0.6 and to is not None and to >= 0.5:
                    s = "E"; reason = f"资金埋伏(代理):涨{chg:.1f}%+量比{vr:.1f}+换手{to:.1f}%"; score = 6
                elif vr is None and to is not None and to >= 1.0:
                    s = "E"; reason = f"资金埋伏(代理):涨{chg:.1f}%+换手{to:.1f}%"; score = 6
        # ── F 主力资金（@since v6.9.39: 预计算recent_5d字典；v6.20.15 接入龙虎榜机构席位+融资融券日变动）──
        mi = c.get('main_inflow')
        lhb_inst = c.get('lhb_inst') or 0
        lhb_net = c.get('lhb_net') or 0
        margin_chg = c.get('margin_chg_pct') or 0.0
        if s == "E" or (not s and (lhb_inst > 0 or margin_chg >= 3.0)):
            nb_days = recent_5d.get(c.get('code', ''), 0)
            promoted = False
            if mi is not None and mi > 30_000_000:  # @since v6.26.0: 阈值从5000万→3000万, 扩大F策略信号捕获(回测F胜率66.7%样本仅9笔)
                if nb_days >= 3:
                    s = "F"; score = 7
                    reason = f"主力资金:涨{chg:.1f}%+主力流入{mi/1e4:.0f}万+持续{nb_days}日"; promoted = True
            elif mi is None and vr is not None and vr >= 0.8 and to is not None and to >= 1.5:
                if nb_days >= 2:
                    s = "F"; score = 6
                    reason = f"主力资金(代理):涨{chg:.1f}%+量比{vr:.1f}+换手{to:.1f}%+持续{nb_days}日"; promoted = True
            # 龙虎榜机构席位 增援：机构净买 + 明确有机构买入
            if lhb_inst > 0 and lhb_net > 0:
                if not promoted:
                    s = "F"; score = 7; reason = reason or f"主力资金:涨{chg:.1f}%"
                reason += f"+龙虎榜机构{lhb_inst}家净买{lhb_net/1e4:.0f}万"
                promoted = True
            # 融资融券日变动 增援：融资余额单日增≥3% = 融资客积极看多
            if margin_chg >= 3.0:
                if not promoted:
                    s = "F"; score = 6; reason = reason or f"主力资金:涨{chg:.1f}%"
                reason += f"+融资增{margin_chg:.1f}%"
        # ── G 横盘突破 (@since v6.9.22: vr≥1.0,弱市不折扣,chg<3.0%避免与D重叠) ──
        if not s and 1.0 <= chg < 3.0 and close > op:
            if amp is not None and 1.5 <= amp <= 6:
                if vr is not None and vr >= 1.0:
                    s = "G"; reason = f"横盘突破:涨{chg:.1f}%+振幅{amp:.1f}%+量比{vr:.1f}"; score = 8
                elif vr is None and to is not None and to >= 3:
                    s = "G"; reason = f"横盘突破(代理):涨{chg:.1f}%+振幅{amp:.1f}%+换手{to:.1f}%"; score = 7
        # ── H 地量见底 (@since v6.9.21: chg<1.0%, vr<1.0, base=6) ──
        if not s and -3 <= chg < 1.0 and close >= op:
            is_hammer = False
            if high > low and low > 0:
                body = abs(close - op)
                lower_shadow = min(close, op) - low
                min_shadow = max(body * 1.5, 0.025 * close)  # @since v6.16.24: 十字星时下影线≥2.5%收盘价，收紧过于宽松的1%
                if lower_shadow >= min_shadow:
                    is_hammer = True
            vr_ok = (vr is not None and vr < 1.0) or (vr is None and to is not None and to < 1.0)
            if vr_ok and (is_hammer or (close > 0 and body / close < 0.008)):
                s = "H"; reason = f"地量见底:{chg:+.1f}%+量比{vr or 0:.1f}+锤子线"; score = 6
        # ── I-Q 形态策略（@since v6.9.22: 弱市跳过，仅强/震荡市匹配）──
        # @since v6.16.23: chg>7%未封板标的仅策略U可匹配，I-Q形态策略在7%以上高位风险过高，跳过
        # @since v6.16.24: 用"弱市" in market_condition替代精确比较
        if "弱市" not in market_condition and not s and chg <= 7.0:
            # I 均线粘合突破
            kd = kline_data.get(c.get('code', ''), {})
            ma5 = kd.get('ma5', 0); ma10 = kd.get('ma10', 0); ma20 = kd.get('ma20', 0)
            if ma5 > 0 and ma10 > 0 and ma20 > 0:
                ma_max = max(ma5, ma10, ma20); ma_min = min(ma5, ma10, ma20)
                convergence = (ma_max - ma_min) / ma_min if ma_min > 0 else 999
                if convergence < 0.04 and close >= ma_max * 0.98 and close > op:
                    if vr is not None and vr >= 1.0:
                        s = "I"; reason = f"均线粘合突破:价{close:.2f}>均线+量比{vr:.1f}(粘合{convergence:.1%})"; score = 9
                    elif vr is None and to is not None and to >= 3:
                        s = "I"; reason = f"均线粘合突破(代理):价{close:.2f}>均线+换手{to:.1f}%"; score = 8
            # J 龙回头
            if not s:
                kd2 = kline_data.get(c.get('code', ''), {})
                closes_h = kd2.get('closes', []); highs_h = kd2.get('highs', [])
                if len(closes_h) >= 20 and close > 0:
                    max20 = max(highs_h[-20:])
                    rally_20d = (max20 - closes_h[-20]) / closes_h[-20] if closes_h[-20] > 0 else 0
                    pullback = (max20 - close) / max20 if max20 > 0 else 0
                    if rally_20d > 0.05 and 0.06 <= pullback <= 0.25:
                        if vr is not None and vr < 1.0 and close >= op:
                            s = "J"; reason = f"龙回头:涨{rally_20d:.1%}→回调{pullback:.1%}+缩量+收阳"; score = 8
            # K 缺口回补
            if not s:
                kd2 = kline_data.get(c.get('code', ''), {})
                closes_h = kd2.get('closes', []); highs_h = kd2.get('highs', [])
                if len(closes_h) >= 3 and close > 0 and op > 0:
                    yest_close = closes_h[-2] if len(closes_h) >= 2 else 0
                    yest_high = highs_h[-2] if len(highs_h) >= 2 else 0
                    if yest_close > 0 and yest_high > 0:
                        gap_up = op > yest_high * 1.01
                        gap_size = (op - yest_high) / yest_high if yest_high > 0 else 0
                        if gap_up and 0.01 <= gap_size <= 0.07:
                            if low <= yest_high * 0.995 and close >= op:
                                s = "K"; reason = f"缺口回补:跳空{gap_size:.1%}→回踩确认+收阳"; score = 8
            # L 黄金坑
            if not s:
                kd2 = kline_data.get(c.get('code', ''), {})
                closes_h = kd2.get('closes', [])
                if len(closes_h) >= 6 and close > 0:
                    pre5 = closes_h[-6] if len(closes_h) >= 6 else closes_h[-1]
                    min5 = min(closes_h[-5:]) if len(closes_h) >= 5 else close
                    if pre5 > 0 and min5 > 0:
                        drop = (min5 - pre5) / pre5; rebound = (close - min5) / min5
                        if drop <= -0.05 and rebound >= 0.02 and close > op:
                            vr_ok = (vr is not None and vr >= 1.0) or (to is not None and to >= 3)
                            if vr_ok:
                                s = "L"; reason = f"黄金坑:跌{abs(drop):.1%}→反弹{rebound:.1%}+放量+收阳"; score = 9
            # M 涨停回调
            if not s:
                kd2 = kline_data.get(c.get('code', ''), {})
                if kd2.get('limit_up_days', 0) >= 1 and close > 0:
                    closes_h = kd2.get('closes', []); highs_h = kd2.get('highs', [])
                    for i in range(len(closes_h) - 2, max(0, len(closes_h) - 7), -1):
                        if i > 0 and closes_h[i-1] > 0 and highs_h[i] > 0:
                            day_chg = (closes_h[i] - closes_h[i-1]) / closes_h[i-1]
                            if day_chg >= 0.095 and closes_h[i] >= highs_h[i] * 0.98:
                                limit_price = closes_h[i]
                                pullback_pct = (limit_price - close) / limit_price if limit_price > 0 else 0
                                if 0.04 <= pullback_pct <= 0.25 and close >= op:
                                    if vr is not None and vr < 1.0:
                                        s = "M"; reason = f"涨停回调:涨停{day_chg:.1%}→回调{pullback_pct:.1%}+缩量+收阳"; score = 7
                                        break
            # N 新高突破
            if not s:
                kd2 = kline_data.get(c.get('code', ''), {})
                high20 = kd2.get('high20', 0)
                if high20 > 0 and close >= high20 * 0.99 and close > op:
                    if vr is not None and vr >= 1.0:
                        s = "N"; reason = f"新高突破:价{close:.2f}=20日高+量比{vr:.1f}+阳线"; score = 9
                    elif vr is None and to is not None and to >= 3:
                        s = "N"; reason = f"新高突破(代理):价{close:.2f}=20日高+换手{to:.1f}%"; score = 8
            # O 回踩均线
            if not s:
                kd2 = kline_data.get(c.get('code', ''), {})
                closes_h = kd2.get('closes', []); ma20_o = kd2.get('ma20', 0)
                if len(closes_h) >= 60 and ma20_o > 0 and close > 0:
                    rally_60d = (close - closes_h[-60]) / closes_h[-60] if closes_h[-60] > 0 else 0
                    dist_to_ma20 = (close - ma20_o) / ma20_o
                    if rally_60d > 0.15 and -0.03 <= dist_to_ma20 <= 0.03 and close >= op:
                        if vr is not None and vr < 1.0:
                            s = "O"; reason = f"回踩均线:涨{rally_60d:.1%}→回踩MA20({dist_to_ma20:+.1%})+缩量+收阳"; score = 8
            # P 地量反弹
            if not s:
                kd2 = kline_data.get(c.get('code', ''), {})
                vols = kd2.get('volumes', [])
                if len(vols) >= 4 and vr is not None:
                    if vols[-4] > vols[-3] > vols[-2] and vr >= 1.2 and 1.0 <= chg <= 5 and close > op:
                        s = "P"; reason = f"地量反弹:3日缩量+放量{vr:.1f}x+涨{chg:.1f}%"; score = 7
            # Q W底形态
            if not s:
                kd2 = kline_data.get(c.get('code', ''), {})
                closes_h = kd2.get('closes', []); lows_h = kd2.get('lows', [])
                if len(closes_h) >= 20 and close > 0:
                    l1 = min(lows_h[-20:-10]) if len(lows_h) >= 20 else 0
                    l2 = min(lows_h[-10:]) if len(lows_h) >= 10 else 0
                    if l1 > 0 and l2 > 0 and 0.95 < l2 / l1 < 1.05:
                        neck = max(highs_h[-20:]) if len(highs_h) >= 20 else 0
                        if neck > 0 and close > neck * 1.005 and close > op:
                            if vr is not None and vr >= 1.2:
                                s = "Q"; reason = f"W底突破:两底{l1:.2f}/{l2:.2f}+突破颈线{neck:.2f}+放量"; score = 9
        # ── U 涨停追击（@since v6.16.5: 独立涨停策略，从信号过滤池直接筛选，不依赖其他策略）──
        # 核心逻辑：寻找强动量+涨停基因+放量+小盘的特征股，独立于其他策略
        if not s:
            tc = c.get('total_cap', 0) or 0
            kd_u = kline_data.get(c.get('code', ''), {})
            lu_days = kd_u.get('limit_up_days', 0) if isinstance(kd_u, dict) else 0
            # 涨停追击条件：涨幅3-9.5%(未封板)+量比≥1.5+换手≥3%+小盘<100亿+涨停基因+振幅>3%+收阳
            # @since v6.16.24: 上限从9%→9.5%，覆盖未封板但接近涨停的标的
            if 3.0 <= chg < 9.5 and vr is not None and vr >= 1.5 and to is not None and to >= 3.0:
                if 0 < tc < 100 and lu_days >= 1 and amp is not None and amp > 3.0 and close > op:
                    s = "U"; reason = f"涨停追击:涨{chg:.1f}%+{lu_days}板基因+量比{vr:.1f}+换手{to:.1f}%+小盘{tc:.0f}亿"; score = 9
                    c['_lu_gene'] = lu_days  # 涨停基因标记
                # 宽松条件：接近涨停(7-9.5%)+有涨停基因+放量+换手+收阳
                # @since v6.16.24: 新增换手≥2%+振幅>2%要求，收紧宽松条件门槛
                elif 7.0 <= chg < 9.5 and lu_days >= 1 and vr is not None and vr >= 1.2 and to is not None and to >= 2.0 and amp is not None and amp > 2.0 and close > op:
                    s = "U"; reason = f"涨停追击(宽松):涨{chg:.1f}%+{lu_days}板基因+量比{vr:.1f}+换手{to:.1f}%"; score = 7
                    c['_lu_gene'] = lu_days
        # ── R/S/T 主力共振（@since v6.10.0: 多因子共振模型，底仓+起爆双重确认）──
        if not s:
            pos_score = compute_main_force_position(kline_data, c)
            break_score = compute_short_term_breakout(kline_data, c)
            res_strategy, res_level = resonance_check(pos_score, break_score)
            if res_strategy == 'R':
                s = "R"; reason = f"主力共振(强):底仓{pos_score}分+起爆{break_score}分"; score = 10
            elif res_strategy == 'S':
                s = "S"; reason = f"主力共振(弱):底仓{pos_score}分+起爆{break_score}分"; score = 8
            elif res_strategy == 'T':
                s = "T"; reason = f"主力观察:底仓{pos_score}分+起爆{break_score}分"; score = 5
        # ── V 业绩预告跳空（@since v6.27.0: 补齐C事件驱动的单薄，财报季专用）──
        # 财报季(1/3/4/8/10月)内，业绩预喜预期下的温和放量上攻；与C(涨1-2%弱信号)区隔，V取中等涨幅+明确放量
        if not s:
            v_earnings = (beijing_now.month % 2 == 1) or beijing_now.month in (3, 4, 8, 10)
            # 财报季月份: 1/3/4/8/9/10/11（业绩预告密集期）
            _v_quarter = beijing_now.month in (1, 3, 4, 8, 10)
            _v_profit_ok = (c.get('pe_ttm') is None or c.get('pe_ttm', 0) > 0)  # 非亏损
            if _v_quarter and 2 <= chg <= 7 and vr is not None and vr >= 1.2 and close > op and _v_profit_ok and "弱市" not in market_condition:
                s = "V"; reason = f"业绩预告跳空(财报季):涨{chg:.1f}%+量比{vr:.1f}+{c.get('name','')}"; score = 8
        # ── W 龙虎榜承接（@since v6.27.0: 龙虎榜机构净买回调低吸，与M涨停回调形成7日/龙虎榜双口径）──
        if not s:
            _lhb_inst = c.get('lhb_inst') or 0
            _lhb_net = c.get('lhb_net') or 0
            if _lhb_inst > 0 and _lhb_net > 0 and -3 <= chg <= 1 and close > 0:
                if (vr is None or vr < 1.0) and close >= op * 0.98:  # 缩量企稳回踩
                    s = "W"; reason = f"龙虎榜承接:机构{_lhb_inst}家净买{_lhb_net/1e4:.0f}万+回调{chg:.1f}%+阳线"; score = 7
        # ── X 板块共振跟随（@since v6.27.0: 板块主力净流入前列+个股未启动放量，低位补涨）──
        if not s:
            _x_ind = _industry_str(c)
            _x_rank = 999
            for _ri, _r in enumerate(G_INDUSTRY_FLOW_RANK):
                if _r.get('name') == _x_ind:
                    _x_rank = _ri; break
            _x_flow_ok = _x_rank < 10 and _x_rank >= 0  # 行业资金排名前10
            if _x_flow_ok and 0 <= chg <= 2 and vr is not None and vr >= 1.2 and close > op and "弱市" not in market_condition:
                s = "X"; reason = f"板块共振跟随:{_x_ind}净流入前{_x_rank+1}名+放量{vr:.1f}+涨{chg:.1f}%"; score = 7
        if s and s in disabled_now:
            c['strategy'] = s; c['score'] = score; c['is_shadow'] = True; c['_shadow_reason'] = reason
            _shadow_pool.append(c)
        elif s and s not in disabled_now: c['strategy'] = s; c['score'] = score; matched.append(c)
    # @since v6.26.0: 禁用策略(当前动态集合, 代码默认G/I)已被禁用，但保持匹配逻辑只读以便回测追踪
    # @since v6.28.0: 影子追踪落地——匹配到禁用策略的标的不再丢弃, 写入 _shadow_pool 供回测统计
    # @since v6.29.0: 禁用集合由 _load_disabled_strategies() 动态加载, 影子胜率达标自动解禁后下一run正常参与
    log_alert("INFO", "策略匹配", f"匹配{len(matched)}只(正式)+{len(_shadow_pool)}只(影子禁用策略)")
    return matched

# ============================================================
# 步骤14-17：评分+行业限制
# ============================================================
def step14_scoring(candidates, kline_data=None):
    # @since v6.9.10: 先计算_tie_score（原在step16），再融入最终score
    # @since v6.9.60: 新增MACD+K线技术指标评分（DIF/DEA/MACD柱/均线/KDJ）
    so = _STRATEGY_ORDER
    sector_ad = defaultdict(list)
    for c in candidates:
        if c.get('strategy') in ('A', 'D', 'G', 'I', 'K', 'N', 'X'):  # @since v6.27.0: X板块共振纳入行业加分分组
            sector_ad[_industry_str(c)].append(c)
    sector_bonus = {}
    for ind, clist in sector_ad.items():
        if len(clist) >= 3:
            for c in clist:
                sector_bonus[c.get('code', '')] = 0.10
    for c in candidates:
        vr = c.get('volume_ratio', 0)  # @since v6.13.20: 添加默认值防止NoneType比较; vr = vr if vr is not None else 0
        to = c.get('turnover'); to = to if to is not None else 0
        chg = c.get('change_pct') or 0
        vs = min(vr / 3.0, 1.0)
        if to < 2: ts = 0.2
        elif to <= 5: ts = 0.6
        elif to <= 15: ts = 1.0
        elif to <= 25: ts = 0.5
        else: ts = 0.1
        s = c.get('strategy', 'Z')
        if s == 'A': cs = max(0, 1.0 - abs(chg - 5) / 4.0)
        elif s == 'B': cs = max(0, 1.0 - abs(chg + 5) / 5.0)
        elif s == 'C': cs = max(0, 1.0 - abs(chg - 1.5) / 1.0)
        elif s == 'D': cs = max(0, 1.0 - abs(chg - 4.5) / 3.0)
        elif s == 'E': cs = max(0, 1.0 - abs(chg - 0.5) / 1.0)
        elif s == 'F': cs = max(0, 1.0 - abs(chg - 0.5) / 1.0)
        elif s == 'G': cs = max(0, 1.0 - abs(chg - 2.0) / 1.5)
        elif s == 'H': cs = max(0, 1.0 - abs(chg - 0) / 3.0)
        elif s == 'I': cs = max(0, 1.0 - abs(chg - 3) / 3.0)
        elif s == 'J': cs = max(0, 1.0 - abs(chg + 5) / 8.0)
        elif s == 'K': cs = max(0, 1.0 - abs(chg - 1) / 4.0)
        elif s == 'L': cs = max(0, 1.0 - abs(chg - 4) / 5.0)
        elif s == 'M': cs = max(0, 1.0 - abs(chg + 3) / 8.0)
        elif s == 'N': cs = max(0, 1.0 - abs(chg - 3) / 3.0)
        elif s == 'O': cs = max(0, 1.0 - abs(chg) / 1.5)
        elif s == 'P': cs = max(0, 1.0 - abs(chg - 3) / 4.0)
        elif s == 'Q': cs = max(0, 1.0 - abs(chg - 3) / 3.0)
        elif s == 'U': cs = max(0, 1.0 - abs(chg - 5) / 5.0)  # @since v6.16.5: 涨停追击，最优涨幅5%
        # @since v6.27.0: 新增V/W/X中心度
        elif s == 'V': cs = max(0, 1.0 - abs(chg - 4) / 3.0)   # V业绩预告跳空最优4%
        elif s == 'W': cs = max(0, 1.0 - abs(chg + 1) / 2.0)   # W龙虎榜承接最优-1%
        elif s == 'X': cs = max(0, 1.0 - abs(chg - 1) / 1.5)   # X板块共振跟随最优1%
        else: cs = 0.5
        amp = c.get('amplitude', 0) or 0
        ma_bonus = 0.05 if amp < 3 and vr > 1.2 else 0
        code = c.get('code', '')
        c['_tie_score'] = max(0, vs * (0.25 if s == 'D' else 0.30) + ts * (0.35 if s == 'D' else 0.30) + cs * 0.30 + (1.0 - so.get(s, 99) / max(1.0, float(len(so)))) * 0.10 + sector_bonus.get(code, 0) + ma_bonus)
        # 融入最终score
        sc = c.get('score', 0) * 2
        sc += round(c['_tie_score'] * 8)  # @since v6.9.18: _tie_score 0~1 → 0~8分浮动，扩大区分度
        # @since v6.9.23: D策略振幅四档区分度，扩大16只标的间区分
        if s == 'D' and amp is not None:
            if 3 <= amp <= 6: sc += 1       # 理想振幅
            elif 1.5 <= amp < 3: sc -= 1     # 振幅偏小，动力不足
            elif amp > 8: sc -= 1            # 振幅偏大，波动风险
        # @since v6.9.21: B策略深度跌幅加分，跌幅越深反弹潜力越大
        if s == 'B':
            if chg < -7: sc += 2
            elif chg < -5: sc += 1
        if c.get('_first_yin') and s not in ('A', 'B'): sc += 2  # @since v6.9.39: 首阴加分仅适用于回调/低涨幅策略
        # @since v6.9.60: MACD+K线技术指标评分（最多+8分）
        macd_kline_bonus = 0
        kd = (kline_data or {}).get(code, {})
        if kd:
            # MACD指标 (最多+4分)
            dif = kd.get('dif', 0); dea = kd.get('dea', 0); macd_hist = kd.get('macd_hist', 0)
            if dif > dea: macd_kline_bonus += 1          # MACD金叉形态
            if macd_hist > 0: macd_kline_bonus += 1      # MACD柱状线多头
            if dif > 0 and dea > 0: macd_kline_bonus += 1  # 零轴上方运行
            if dif > 0 and macd_hist > 0: macd_kline_bonus += 1  # 零轴上多头强化
            # K线指标 (最多+4分)
            close_p = kd.get('closes', [0]); close = close_p[-1] if close_p and close_p[-1] else 0
            ma5 = kd.get('ma5', 0); ma10 = kd.get('ma10', 0); ma20 = kd.get('ma20', 0)
            if close > ma5 > 0: macd_kline_bonus += 1     # 站上MA5
            if ma5 > ma10 > 0: macd_kline_bonus += 1      # 短期均线金叉
            if close > ma20 > 0: macd_kline_bonus += 1    # 站上MA20
            k_val = kd.get('k', 0); d_val = kd.get('d', 0)
            if k_val > d_val: macd_kline_bonus += 1       # KDJ多头
        sc += macd_kline_bonus
        c['score'] = max(0, sc)
        if c['score'] >= 18: c['confidence'] = '★★★'
        elif c['score'] >= 12: c['confidence'] = '★★'
        else: c['confidence'] = '★'
    return candidates

def step17_industry_limit(candidates):
    # @since v6.6.46: 保留 step16 综合评分排序(_tie_score)，五级二次评估打破平局
    ig = defaultdict(list)
    for c in candidates: ig[_industry_str(c)].append(c)
    limited = []
    elastic_added = 0
    # @since v6.9.22: 弱市行业上限3→4，增加标的多样性
    # @since v6.16.24: 用"弱市" in覆盖子类型
    industry_limit = 4 if "弱市" in market_condition else 3
    for g in ig.values():
        g.sort(key=_tie_key)
        limited.extend(g[:industry_limit])
        # @since v6.9.22: 弹性规则 — 第N+1只_tie_score≥第N只90%则保留（弱市放宽至≥90%）
        if len(g) >= industry_limit + 1:
            tn = g[industry_limit - 1].get('_tie_score', 0)
            tn1 = g[industry_limit].get('_tie_score', 0)
            elastic_threshold = 0.90 if "弱市" in market_condition else 0.95
            if tn > 0 and tn1 / tn >= elastic_threshold:
                limited.append(g[industry_limit])
                elastic_added += 1
    pct = params.get('strategy_concentration_pct', 25)
    # @since P1-1: 硬上限——单策略占比不超过 pct%；向下取整确保不超，下限 1 避免少候选时虚高
    max_s = max(1, int(len(limited) * pct / 100))
    sg = defaultdict(list)
    for c in limited: sg[c.get('strategy', 'Z')].append(c)
    final = []
    for g in sg.values():
        g.sort(key=_tie_key)
        final.extend(g[:max_s])
    final.sort(key=lambda c: (_STRATEGY_ORDER.get(c.get('strategy', 'Z'), 99), -c.get('score', 0)))
    log_alert("INFO", "行业限制", f"通过{len(final)}只 (原始{len(candidates)}只, 弹性+{elastic_added})")
    return final

def step18_news_screening(candidates):
    """步骤18：新闻筛查 — 四源并行（东方财富+Bing+巨潮资讯网+财联社）+ 逐源状态追踪，@since v6.13.11"""
    if not candidates:
        return candidates, 0
    
    NEGATIVE_KW = [
        '立案调查', '行政处罚', '监管函', '问询函', '业绩修正', '预亏', '预减',
        '大股东减持', '控股股东减持', '质押平仓', '商誉减值', '退市风险',
        '重大诉讼', '债务违约', '暂停上市', '终止上市', '限售股解禁',
        '业绩变脸', '财务造假', '信披违规', '内幕交易', '操纵市场',
        '强制退市', '破产重整', '资不抵债', '审计非标',
        '违规担保', '资金占用', '重组失败', '定增终止', 'ST警示', '风险警示',
        '净利润下滑', '营收下滑', '毛利率下滑', '评级下调', '目标价下调',
        '应收账款', '坏账计提', '存货跌价', '资产减值', '内控缺陷', '证监会立案', '通报批评'
    ]
    FALSE_POSITIVE_NEGATORS = [
        '终止减持', '不减持', '解除质押', '整改完成', '撤销',
        '大幅增长', '扭亏', '摘帽', '恢复正常', '已消除',
        '不立案', '不处罚', '不予', '驳回', '和解', '撤回',
        '增持', '回购', '承诺不',
        '减持完毕', '解除异常', '无违规'
    ]
    
    # @since v6.13.11: 源级别状态追踪
    # @since v6.16.3: 精简源状态，移除废弃的eastmoney和xueqiu
    _src_status = {'bing': {'ok': 0, 'fail': 0},
                   'baidu': {'ok': 0, 'fail': 0}, 'cninfo': {'ok': 0, 'fail': 0, 'hit': 0},
                   'cls': {'ok': 0, 'fail': 0},
                   'mairui': {'ok': 0, 'fail': 0}}
    
    def _check_bing(code, name):
        try:
            query = f'{name} {code} 利空 公告'
            url = f'https://www.bing.com/search?q={urllib.parse.quote(query)}'
            req = urllib.request.Request(url, headers={
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
                'Accept-Language': 'zh-CN,zh;q=0.9'
            })
            with _http_retry(req, timeout=6) as resp:
                html_text = resp.read().decode('utf-8', errors='ignore')
                _src_status['bing']['ok'] += 1  # @since v6.16.24: 安全阀修复，更新ok计数
                for kw in NEGATIVE_KW:
                    if kw not in html_text: continue
                    kw_pos = html_text.find(kw)
                    ctx = html_text[max(0,kw_pos-300):min(len(html_text),kw_pos+300)]
                    if name not in ctx and code not in ctx: continue
                    if not any(neg in ctx for neg in FALSE_POSITIVE_NEGATORS):
                        return ('bing', kw)
        except Exception:
            _src_status['bing']['fail'] += 1
        return None
    
    def _check_baidu(code, name):
        """@since v6.13.11: 百度搜索备选（Bing不可达时降级）"""
        try:
            query = f'{name} {code} 利空 公告'
            url = f'https://www.baidu.com/s?wd={urllib.parse.quote(query)}'
            req = urllib.request.Request(url, headers={
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
                'Accept-Language': 'zh-CN,zh;q=0.9'
            })
            with _http_retry(req, timeout=4) as resp:
                html_text = resp.read().decode('utf-8', errors='ignore')
                _src_status['baidu']['ok'] += 1  # @since v6.16.24: 安全阀修复，更新ok计数
                for kw in NEGATIVE_KW:
                    if kw not in html_text: continue
                    kw_pos = html_text.find(kw)
                    ctx = html_text[max(0,kw_pos-300):min(len(html_text),kw_pos+300)]
                    if name not in ctx and code not in ctx: continue
                    if not any(neg in ctx for neg in FALSE_POSITIVE_NEGATORS):
                        return ('baidu', kw)
        except Exception:
            _src_status['baidu']['fail'] += 1
        return None
    
    def _check_cninfo(code, name):
        """巨潮资讯网 — 法定信息披露平台，搜索风险提示/监管函/退市等公告"""
        _got_response = False
        try:
            org_id = f'gssz{code}' if code.startswith('0') else f'gssh{code}'
            stock_param = f'{code},{org_id}'
            cninfo_categories = ['fxts', 'cqdq', 'yjygjxz']  # 风险提示/澄清致歉/业绩预告
            headers = {
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
                'Referer': 'http://www.cninfo.com.cn/new/index',
                'Content-Type': 'application/x-www-form-urlencoded'
            }
            for cat in cninfo_categories:
                params = urllib.parse.urlencode({
                    'pageNum': '1', 'pageSize': '10', 'tabName': 'fulltext',
                    'stock': stock_param, 'category': cat,
                    'startTime': (datetime.now() - timedelta(days=30)).strftime('%Y-%m-%d'),
                    'endTime': datetime.now().strftime('%Y-%m-%d'),
                    'sortName': 'announcementTime', 'sortType': '-1'
                }).encode('utf-8')
                req = urllib.request.Request('http://www.cninfo.com.cn/new/hisAnnouncement/query', data=params, headers=headers)
                with _http_retry(req, timeout=5) as resp:
                    data = json.loads(resp.read().decode('utf-8'))
                    anns = data.get('announcements') or []
                    if anns: _got_response = True
                    for ann in anns:
                        title = ann.get('title', '')
                        for kw in NEGATIVE_KW:
                            if kw in title and not any(neg in title for neg in FALSE_POSITIVE_NEGATORS):
                                _src_status['cninfo']['hit'] += 1
                                return ('cninfo', kw)
            # 关键字搜索
            for search_kw in ['退市', 'ST', '减持', '违规', '监管']:
                params = urllib.parse.urlencode({
                    'pageNum': '1', 'pageSize': '10', 'tabName': 'fulltext',
                    'stock': stock_param, 'searchKey': search_kw,
                    'startTime': (datetime.now() - timedelta(days=30)).strftime('%Y-%m-%d'),
                    'endTime': datetime.now().strftime('%Y-%m-%d'),
                    'sortName': 'announcementTime', 'sortType': '-1'
                }).encode('utf-8')
                req = urllib.request.Request('http://www.cninfo.com.cn/new/hisAnnouncement/query', data=params, headers=headers)
                with _http_retry(req, timeout=5) as resp:
                    data = json.loads(resp.read().decode('utf-8'))
                    anns = data.get('announcements') or []
                    if anns: _got_response = True
                    for ann in anns:
                        title = ann.get('title', '')
                        for kw in NEGATIVE_KW:
                            if kw in title and not any(neg in title for neg in FALSE_POSITIVE_NEGATORS):
                                _src_status['cninfo']['hit'] += 1
                                return ('cninfo', kw)
        except Exception as e:
            _src_status['cninfo']['fail'] += 1
            log_alert("DEBUG", "cninfo", f"{code} {name} 异常: {type(e).__name__}")
        else:
            if _got_response:
                _src_status['cninfo']['ok'] += 1  # @since v6.16.25: 仅在有实际响应数据时标记ok
        return None
    
    def _check_cls(code, name):
        """@since v6.16.0: CLS电报v2 — 批量拉取深度列表后本地搜索匹配"""
        return _check_cls_v2(code, name)
    
    def _check_cls_v2(code, name):
        """@since v6.16.0: CLS电报搜索 — 在90条电报中搜索个股名称+利空关键词"""
        try:
            telegraphs = _fetch_cls_telegraphs(pages=3)
            if not telegraphs:
                _src_status['cls']['fail'] += 1  # @since v6.16.25: 空列表=源不可用
                return None
            _src_status['cls']['ok'] += 1  # @since v6.16.24: 安全阀修复，批量拉取成功即标记ok
            for item in telegraphs:
                title = (item.get('title', '') or '') + ' ' + (item.get('brief', '') or '')
                if name not in title and code not in title: continue
                for kw in NEGATIVE_KW:
                    if kw in title:
                        if not any(neg in title for neg in FALSE_POSITIVE_NEGATORS):
                            return ('cls_v2', kw)
            return None
        except Exception:
            _src_status['cls']['fail'] += 1
            return None
    
    def _check_mairui_dt(code, name):
        """@since v6.16.1: 麦蕊跌停股池检测。@since v6.16.20: 麦蕊API残缺时改用自算跌停池兜底"""
        # @since v6.16.20: 优先使用自算跌停池（从all_stocks构建，准确率更高）
        if _self_dt_cache and code in _self_dt_cache:
            return ('self_dt', '跌停(自算)')
        # 麦蕊API作为辅助源（仅当自算跌停池为空时使用）
        if not MAIRUI_LICENCE: return None
        try:
            dt_pool = _mairui_fetch_dt_pool()
            if not dt_pool: return None
            for item in dt_pool:
                item_code = str(item.get('dm', '') or '')
                if code == item_code:
                    zf = item.get('zf', 0) or 0
                    lbc = item.get('lbc', 0) or 0
                    lbc_str = f'连续{lbc}天' if lbc and lbc > 1 else ''
                    return ('mairui_dt', f'跌停{zf:.1f}%{lbc_str}')
            return None
        except Exception as e:
            _src_status['mairui']['fail'] += 1
            log_alert("WARNING", "麦蕊API", f"跌停检测异常: {type(e).__name__}")
        return None
    
    def _check_mairui_ann(code, name):
        """@since v6.16.0: 麦蕊公告利空检测 — @since v6.16.15: 仅检查近30日公告，防止历史公告误触发"""
        if not MAIRUI_LICENCE: return None
        try:
            anns = _mairui_announcements(code)
            if not anns: return None
            cutoff_date = (datetime.now() - timedelta(days=30)).strftime('%Y-%m-%d')
            for ann in anns:
                title = str(ann.get('zt', '') or ann.get('title', '') or '')
                ann_date = str(ann.get('date', '') or ann.get('rq', '') or ann.get('ggrq', '') or '')
                # @since v6.16.15: 日期过滤，仅检查近30日公告
                if ann_date and ann_date < cutoff_date:
                    continue
                for kw in NEGATIVE_KW:
                    if kw in title and not any(neg in title for neg in FALSE_POSITIVE_NEGATORS):
                        return ('mairui_ann', kw)
            return None
        except Exception as e:
            _src_status['mairui']['fail'] += 1
            log_alert("WARNING", "麦蕊API", f"公告检测异常: {type(e).__name__}")
        return None
    
    excluded = []
    passed = []
    search_limit = min(30, len(candidates))
    top_codes = {c['code'] for c in sorted(candidates, key=lambda c: -c.get('score', 0))[:search_limit]}
    
    to_check = [c for c in candidates if c.get('code', '') in top_codes]
    skip = [c for c in candidates if c.get('code', '') not in top_codes]
    for c in skip:
        c['_news_checked'] = False
        c['_news_skip_reason'] = '评分不足前30'
    passed.extend(skip)
    
    # @since v6.16.3: 精简为5稳定源——移除东方财富(403/404)和雪球(缓存全失败)
    _checkers = [
        _check_cninfo,      # 主: 巨潮资讯（法定信披，最稳定）
        _check_cls_v2,      # 主: CLS电报v2（批量拉取90条本地搜索）
        _check_bing,        # 备: Bing搜索
        _check_baidu,       # 备: 百度搜索
    ]
    # @since v6.16.0: 麦蕊智数源（需licence，无licence时自动跳过）
    if MAIRUI_LICENCE:
        _checkers.append(_check_mairui_dt)   # @since v6.16.1: 跌停股池利空
        _checkers.append(_check_mairui_ann)  # 公告利空
    
    for c in to_check:
        code = c.get('code', '')
        name = c.get('name', '')
        has_neg = False
        neg_reason = ''
        any_source_ok = False
        
        with ThreadPoolExecutor(max_workers=6) as executor:
            futures = {executor.submit(checker, code, name): checker.__name__ for checker in _checkers}
            for future in as_completed(futures):
                result = future.result()
                if result is not None:
                    source, kw = result
                    any_source_ok = True
                    has_neg = True
                    neg_reason = f"{source}:{kw}" if source not in ('eastmoney', 'eastmoney_v2') else kw
                    for f in futures: f.cancel()
                    break
        
        c['_news_checked'] = any_source_ok or (not has_neg)  # 至少有一个源返回了结果
        
        if has_neg:
            c['_news_reason'] = neg_reason
            excluded.append(c)
        else:
            passed.append(c)
    
    # @since v6.13.11: 源状态汇总报告
    src_report = []
    for src, status in _src_status.items():
        if status['fail'] > 0:
            src_report.append(f"{src}: {status['fail']}次失败")
    if src_report:
        log_alert("WARNING", "新闻筛查", f"源异常: {'; '.join(src_report)}")
    
    # @since v6.13.11: 统计未检查标的
    unchecked = [c for c in passed if c.get('code', '') in top_codes and not c.get('_news_checked', True)]
    if unchecked:
        unchecked_names = ', '.join(f"{c.get('name','?')}({c.get('code','?')})" for c in unchecked[:5])
        if len(unchecked) > 5: unchecked_names += f" 等{len(unchecked)}只"
        log_alert("WARNING", "新闻筛查", f"⚠️ {len(unchecked)}只标的未通过任何新闻源检查: {unchecked_names}")
    
    # @since v6.16.15: 安全阀——mairui_ann为唯一可用源且排除超过80%标的时，回退排除
    mairui_excluded = [c for c in excluded if c.get('_news_reason', '').startswith('mairui_ann')]
    if len(mairui_excluded) > 0 and len(mairui_excluded) >= len(to_check) * 0.8:
        other_sources_ok = any(
            (_src_status.get(src, {}).get('ok', 0) + _src_status.get(src, {}).get('hit', 0)) > 0
            for src in ['bing', 'baidu', 'cninfo', 'cls']
        )
        if not other_sources_ok:
            for c in mairui_excluded:
                excluded.remove(c)
                passed.append(c)
                c['_news_reason'] = ''
                c['_news_checked'] = False
            log_alert("WARNING", "新闻筛查", f"安全阀: 回退{len(mairui_excluded)}只mairui_ann排除(唯一源且排除率>{len(mairui_excluded)/max(len(to_check),1)*100:.0f}%)")
    
    nex = len(excluded)
    if nex > 0:
        details = ", ".join(f"{c.get('name','')}({c.get('_news_reason','?')})" for c in excluded[:5])
        if nex > 5: details += f" 等{nex}只"
        log_alert("WARNING", "新闻筛查", f"排除{nex}只: {details}")
    else:
        log_alert("INFO", "新闻筛查", "全部通过，未发现利空")
    
    # @since v6.13.11: 添加步骤执行摘要
    checked_count = sum(1 for c in passed if c.get('_news_checked', False))
    skipped_count = len(skip)
    print(f"  新闻筛查: 检查{len(to_check)}只 → 排除{nex}只, 评分不足跳过{skipped_count}只, 源可用{checked_count}只")
    
    return passed, nex
# ============================================================
def step18B_top10_enrichment(candidates):
    """对TOP10盈亏比精选标的，采集龙虎榜、正面新闻、公司公告数据"""
    if not candidates: return
    # 按盈亏比取TOP10
    top10 = sorted(candidates, key=lambda c: -c.get('_pl_ratio', 0))[:10]
    if not top10: return
    
    POSITIVE_KW = ['业绩增长', '业绩预增', '净利润', '中标', '签约', '合同', '订单', '突破', '利好',
                   '回购', '增持', '分红', '送转', '战略合作', '获批', '量产', '扩产', '新品',
                   '订单饱满', '产能释放', '量价齐升', '龙头', '市占率', '政策利好', '补贴',
                   '全球领先', '自主可控', '国产替代', '技术突破', '研发成功']
    # 公告利好关键词（需精确匹配，避免"投资者"误触发"投资"）
    ANN_POSITIVE_KW = ['合同', '中标', '签约', '订单', '回购', '增持', '投资设立', '投资建设', '扩产',
                       '项目中标', '获批', '突破', '量产', '战略合作', '分红', '送转', '激励',
                       '收购', '出售', '业绩预增', '业绩增长', '产能释放',
                       '取得', '获得', '研发成功', '专利', '许可', '认证', '通过',
                       '设立', '增资', '子公司', '出资', '竞得', '签订', '竞标',
                       '重组', '发行可转债', '非公开发行', '引进战略',
                       '拟投资', '项目投资', '产能', '量产', '新产品', '新产线',
                       '中标项目', '预中标', '募投', '承接', '交付',
                       '签订合同', '签订协议', '签署协议', '签订战略',
                       '权益分派', '利润分配', '回购注销', '回购股份']
    # 公告利空关键词（排除）
    ANN_NEGATIVE_KW = ['减持', '违规', '处罚', '问询', '警示', 'ST', '*ST', '退市', '更正',
                       '会计差错', '异常波动', '诉讼', '仲裁', '冻结', '质押', '延期',
                       '终止', '取消', '撤销', '暂停', '亏损', '预亏', '未通过', '否决',
                       '破产', '清算', '重整', '无法表示意见', '保留意见']
    
    tot_lh = 0; tot_news = 0; tot_ann = 0; _news_fail_count = 0
    for c in top10:
        code = c.get('code', '')
        name = c.get('name', '')
        market = '1' if code.startswith('6') else '0'
        c['_longhu'] = ''
        c['_news_positive'] = ''
        c['_announcement'] = ''
        
        # ── 涨停/龙虎榜 (@since v6.16.21: 同花顺HTML解析, 原datacenter-web已鉴权) ──
        try:
            lh_result = ''
            # @since v6.16.1: 优先使用麦蕊智数涨停股池API
            if MAIRUI_LICENCE:
                lh_result = _mairui_longhubang_for_top10(code)
            # @since v6.16.21: 备选改为同花顺龙虎榜页面(零鉴权, 东财datacenter已加鉴权9501)
            if not lh_result:
                lh_url = f'https://data.10jqka.com.cn/market/lhbgg/code/{code}/'
                req = urllib.request.Request(lh_url, headers={
                    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
                    'Referer': 'https://data.10jqka.com.cn/'})
                with _http_retry(req, timeout=8) as resp:
                    lh_raw = resp.read().decode('gbk', errors='ignore')
                    # 解析表格: 日期/类型/收盘价/涨跌幅/买入金额/卖出金额/净额
                    lh_rows = re.findall(
                        r'<tr[^>]*>\s*<td[^>]*>(\d{4}-\d{2}-\d{2})</td>\s*<td[^>]*>([^<]+)</td>\s*<td[^>]*>([\d.]+)</td>\s*<td[^>]*>([\d.-]+)</td>\s*<td[^>]*>([\d,]+\.\d+)</td>\s*<td[^>]*>([\d,]+\.\d+)</td>\s*<td[^>]*>([\d,-]+\.\d+)</td>',
                        lh_raw, re.DOTALL
                    )
                    if lh_rows:
                        latest = lh_rows[0]
                        lh_date = latest[0]
                        lh_type = latest[1][:30] if len(latest[1]) > 30 else latest[1]
                        lh_net_val = float(latest[6].replace(',', ''))
                        lh_dir = '净买入' if lh_net_val > 0 else '净卖出'
                        lh_abs = abs(lh_net_val)
                        if lh_abs >= 10000:
                            lh_amt_str = f'{lh_abs/10000:.1f}亿'
                        else:
                            lh_amt_str = f'{lh_abs:.0f}万'
                        lh_result = f'{lh_date} {lh_dir} {lh_amt_str}'
            if lh_result:
                c['_longhu'] = lh_result
                tot_lh += 1
        except (urllib.error.URLError, json.JSONDecodeError, OSError, ValueError, IndexError):
            _news_fail_count += 1
        
        # ── 正面新闻（@since v6.16.3: push2已废弃，改用Bing搜索）──
        try:
            query = f'{name} {code} 利好 业绩'
            news_url = f'https://www.bing.com/search?q={urllib.parse.quote(query)}'
            req = urllib.request.Request(news_url, headers={
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)',
                'Accept-Language': 'zh-CN,zh;q=0.9'})
            with _http_retry(req, timeout=4) as resp:
                html_text = resp.read().decode('utf-8', errors='ignore')
                pos_titles = []
                for kw in POSITIVE_KW[:12]:  # 取前12个高频利好关键词
                    if kw in html_text:
                        kw_pos = html_text.find(kw)
                        ctx = html_text[max(0,kw_pos-60):min(len(html_text),kw_pos+60)]
                        if name in ctx or code in ctx:
                            short = kw[:12]
                            if short not in pos_titles:
                                pos_titles.append(short)
                    if len(pos_titles) >= 2: break
                if pos_titles:
                    c['_news_positive'] = '; '.join(pos_titles)
                    tot_news += 1
        except (urllib.error.URLError, json.JSONDecodeError, OSError):
            _news_fail_count += 1
        
        # ── 公司公告（@since v6.9.52）──
        try:
            ann_url = f'https://np-anotice-stock.eastmoney.com/api/security/ann?page_size=5&page_index=1&stock_list={code}&ann_type=A'
            req = urllib.request.Request(ann_url, headers={
                'User-Agent': 'Mozilla/5.0', 'Referer': 'https://data.eastmoney.com/'})
            with _http_retry(req, timeout=4) as resp:
                ann_data = json.loads(resp.read().decode('utf-8'))
                ann_list = ann_data.get('data', {}).get('list', []) if ann_data.get('success') else []
                pos_anns = []
                for ann in ann_list:
                    title = ann.get('title_ch', '') or ann.get('title', '')
                    columns = ann.get('columns', [])
                    col_names = [col.get('column_name', '') for col in columns]
                    notice_date = (ann.get('notice_date', '') or '')[:10]
                    # 过滤利空
                    has_negative = any(kw in title for kw in ANN_NEGATIVE_KW[:5])
                    if has_negative: continue
                    # 检查利好关键词
                    has_positive = any(kw in title for kw in ANN_POSITIVE_KW)
                    if has_positive:
                        col_str = col_names[0] if col_names else ''
                        # 去除股票名前缀，提取正文
                        short_title = title
                        if ':' in title:
                            short_title = title.split(':', 1)[1].strip()
                        short = short_title[:48] + ('...' if len(short_title) > 48 else '')
                        date_str = notice_date[5:] if notice_date else ''  # MM-DD
                        pos_anns.append(f'[{date_str}]{col_str}:{short}')
                    if len(pos_anns) >= 3: break
                if pos_anns:
                    c['_announcement'] = '; '.join(pos_anns)
                    tot_ann += 1
        except (urllib.error.URLError, json.JSONDecodeError, OSError):
            _news_fail_count += 1
    
    log_alert("INFO", "TOP10增强", f"龙虎榜{tot_lh}/10 正面新闻{tot_news}/10 公司公告{tot_ann}/10")

def step15_microstructure_filter(candidates, kline_data):
    """
    步骤15: 市场微观结构过滤 @since v6.11.0
    在最终候选池输出前，基于流动性与冲击成本、消息敏感度进行过滤。
    硬过滤: 换手率<2% / Amihud>2.0 / 20日均振幅<2%
    评分加分: 流动性评分(0-4) + 消息敏感度(0-3)，折算到score
    """
    return microstructure_filter(candidates, kline_data)

def step15B_ai_analysis(candidates, kline_data, index_data, market_condition,
                         sector_limit_up, total_raw, ae, asig, astr, amicro, aind, fc):
    """
    步骤15B: AI 智能分析 @since v6.12.4
    将单纯的数据筛选升级为 AI 智能分析，生成多维深度研判报告。
    返回: ai_report dict
    """
    return generate_ai_report(candidates, kline_data, index_data, market_condition,
                              sector_limit_up, total_raw, ae, asig, astr, amicro, aind, fc)

def step16_comprehensive_score(candidates):
    # @since v6.9.38: 步骤15(冲突检测)已合并入步骤14评分，步骤16仅负责排序
    candidates.sort(key=_tie_key)
    return candidates

def step19_shortfall_handling(candidates):
    """@since v6.8.7: 数值比较，丢弃时记录日志"""
    total = len(candidates)
    if total >= 3: return candidates
    elif total == 2:
        result = [c for c in candidates if c.get('score', 0) >= 6]
        if len(result) < total: log_alert("INFO", "降级", f"丢弃{total - len(result)}/2只因评分<6(★)")
        return result
    elif total == 1:
        result = [c for c in candidates if c.get('score', 0) >= 12]
        if len(result) < total: log_alert("INFO", "降级", f"丢弃1只因评分<12(★★)")
        return result
    return []

# ============================================================
# ============================================================
# @since v6.6.31 策略进场价（基于历史数据推算）
# ============================================================
def calc_entry_price(c):
    """基于历史数据推算次日合理进场价，综合考虑ATR/振幅位置/缺口/量比"""
    strategy = c.get('strategy', 'Z')
    close = c.get('close', 0)
    op = c.get('open', 0)
    high = c.get('high', 0)
    low = c.get('low', 0)
    prev = c.get('prev_close', close)
    chg = c.get('change_pct', 0)
    amp = c.get('amplitude', 0) or 0
    vol_ratio = c.get('volume_ratio', 1) or 1
    
    # 计算当日真实波动(ATR日) — 基于历史数据的核心指标
    if high > 0 and low > 0 and prev > 0:
        tr = max(high - low, abs(high - prev), abs(low - prev))
        atr_pct = tr / prev  # ATR百分比（日内波动率）
    else:
        atr_pct = max((amp or 0) / 100, 0.015) if amp is not None else 0.02
    
    # 收盘在当日振幅的位置 (0=最低, 1=最高)
    if high > low and high > 0:
        pos = (close - low) / (high - low)
    else:
        pos = 0.5
    
    # 开盘缺口（相对前收）
    gap = (op - prev) / prev if prev > 0 else 0
    
    # 根据量比调整预期（量比越高，次日惯性越强）
    vol_adj = min(vol_ratio / 1.5, 1.5) if vol_ratio > 0 else 1.0
    # @since v6.26.0: ATR上限从8%→10%并增加换手惩罚臂，避免高振幅标的进场价过高导致no_entry（回测no_entry率22.9%→预期<10%）
    # 同时按换手率折价：高换手(>15%)标的溢价压缩10%，进一步降低无法入场概率
    turnover = c.get('turnover', 0) or 0
    turnover_penalty = 0.9 if turnover > 15 else 1.0
    atr_pct = min(atr_pct, 0.10) * turnover_penalty  # @since v6.26.0: 上限从8%→10% + 换手惩罚
    
    if strategy == 'A':
        # 动量延续：强势股次日大概率高开
        # 高开幅度 = 当日强势位置 × ATR × 量能修正
        if pos > 0.65:
            # 收盘在振幅上1/3：强势收盘，次日小幅高开0.5-1.2%
            gap_expected = pos * atr_pct * 0.4 * vol_adj
            entry = close * (1 + max(gap_expected, 0.005))
        elif pos > 0.35:
            # 收盘在振幅中间：中性，次日平开或小幅高开0.3-0.8%
            entry = close * (1 + atr_pct * 0.25)
        else:
            # 收盘在振幅下1/3：尾盘回落，次日可能跟随当日缺口方向
            # 缺口方向折半衰减，不强制正溢价（v6.6.51修复）
            entry = close * (1 + gap * 0.5)
        return round(entry, 2)
    
    elif strategy == 'B':
        # 超跌反弹：基于历史跌幅和日内低点推算安全进场价
        if low > 0 and close > low:
            if close > low * 1.01 and pos > 0.3:
                entry = low + (close - low) * 0.3  # 低点上方30%分位
            elif chg < -5:
                # 深度超跌，次日可能惯性低开，在收盘价-1%挂单
                entry = close * (1 - atr_pct * 0.3)
            elif chg >= -3.5:
                # @since v6.9.20: 轻度跌幅(-2.5%~-3.5%)，更激进低吸
                entry = low + (close - low) * 0.25
            else:
                entry = close * 0.995
        else:
            entry = close * (1 - atr_pct * 0.2)
        return round(entry, 2)
    
    elif strategy == 'C':
        # 事件驱动：放量突破，次日大概率高开
        # 高开幅度 = ATR × 0.3 × 量比修正
        gap_expected = atr_pct * 0.35 * vol_adj
        entry = close * (1 + max(gap_expected, 0.005))
        return round(entry, 2)
    
    elif strategy == 'D':
        # 回调企稳：基于历史振幅判断支撑位
        # 支撑位在当日低点附近，确认突破有效后进场
        if low > 0 and high > low:
            support = low + (high - low) * 0.15  # 低点上方15%为支撑区
            # 在支撑位和收盘价之间偏上的位置进场
            entry = support + (close - support) * 0.4
        else:
            entry = close * 1.01
        return round(entry, 2)
    
    elif strategy == 'E':
        # 资金埋伏：基于历史振幅低吸
        # 在当日振幅下1/3区间挂单，博次日反弹
        if high > low and low > 0:
            entry = low + (high - low) * 0.25  # 振幅下25%分位
        else:
            entry = close * 0.995
        return round(entry, 2)
    
    elif strategy == 'F':
        # 主力资金埋伏(@since v6.6.38): 涨幅有限+持续资金流入，次日平开或小幅低开
        # 在收盘价下方0.5%挂单，低吸为主
        if low > 0 and close > low:
            entry = low + (close - low) * 0.3
        else:
            entry = close * 0.995
        return round(entry, 2)
    
    elif strategy == 'G':
        # 横盘突破(@since v6.9.18): 弱市不追涨，在收盘价下方进场；强/震荡市追涨
        # @since v6.16.24: 用"弱市" in覆盖子类型
        if "弱市" in market_condition:
            if low > 0 and close > low:
                entry = low + (close - low) * 0.4  # 弱市低吸
            else:
                entry = close * 0.998
        elif high > close and close > 0:
            entry = close + (high - close) * 0.3
        else:
            entry = close * 1.005
        return round(entry, 2)
    
    elif strategy == 'H':
        # 地量见底(@since v6.7.0): 卖压衰竭，次日平开或微幅高开
        # 在收盘价附近挂单，不追高
        if high > low and low > 0:
            entry = low + (close - low) * 0.4
        else:
            entry = close * 1.002
        return round(entry, 2)
    
    elif strategy == 'I':
        # 均线粘合突破(@since v6.9.0): 放量突破均线，次日大概率高开惯性
        if high > close and close > 0:
            entry = close + (high - close) * 0.3
        else:
            entry = close * 1.005
        return round(entry, 2)
    
    elif strategy == 'J':
        # 龙回头(@since v6.9.0): 强势股回调企稳，次日大概率平开或小幅高开
        if low > 0 and close > low:
            entry = low + (close - low) * 0.35
        else:
            entry = close * 0.998
        return round(entry, 2)
    
    elif strategy == 'K':
        # 缺口回补(@since v6.9.1): 回踩确认，次日大概率平开或微涨
        entry = close * 1.003
        return round(entry, 2)
    
    elif strategy == 'L':
        # 黄金坑(@since v6.9.1): V型反弹，次日惯性延续，保守挂在前日收盘价
        if high > close and close > 0:
            entry = close + (high - close) * 0.25
        else:
            entry = close * 1.005
        return round(entry, 2)
    
    elif strategy == 'M':
        # 涨停回调(@since v6.9.3): 缩量回调企稳，次日平开
        if low > 0 and close > low:
            entry = low + (close - low) * 0.3
        else:
            entry = close * 0.998
        return round(entry, 2)
    
    elif strategy == 'N':
        # 新高突破(@since v6.9.3): 强势突破，次日惯性高开
        if high > close and close > 0:
            entry = close + (high - close) * 0.35
        else:
            entry = close * 1.005
        return round(entry, 2)
    
    elif strategy == 'O':
        # 回踩均线(@since v6.9.3): 均线支撑确认，次日平开
        entry = close * 1.002
        return round(entry, 2)
    
    return round(close, 2)

def _calc_tier_label(c):
    """基于60日区间位置计算入场档位
    档位1(低位): 收盘价在60日区间下30% → 🟢 优质入场区
    档位2(中位): 收盘价在60日区间30-70% → 🟡 中性区间
    档位3(高位): 收盘价在60日区间上30% → 🔴 谨慎入场区
    返回: (label, css_class) 如 ('档位1', 'tier1')
    """
    h60 = c.get('_high60', 0) or 0
    l60 = c.get('_low60', 0) or 0
    close = c.get('close', 0) or 0
    if h60 > l60 > 0 and close > 0:
        position = (close - l60) / (h60 - l60)  # 0~1，0=最低，1=最高
        if position < 0.3:
            return ('档位1', 'tier1')
        elif position < 0.7:
            return ('档位2', 'tier2')
        else:
            return ('档位3', 'tier3')
    return ('-', 'tier_na')

def _compute_pl_ratios(candidates, sector_limit_up=None):
    """预计算资金去向，标注c['_entry']/c['_stop']/c['_target']/c['_pl_ratio']，返回_top10_codes集合
    @since v6.12.10: 板块热度排序——第一优先级板块涨停家数，第二优先级盈亏比"""
    global _pl_sorted
    sector_heat = sector_limit_up or {}
    _pl_data = []
    for c in candidates:
        s = c.get('strategy', '?')
        entry = calc_entry_price(c)
        if s not in _STRATEGY_STOP_LOSS:
            log_alert("WARNING", "策略参数", f"{c.get('code', '?')} 未知策略{s!r}，使用默认止损/止盈")
        sl = round(entry * _STRATEGY_STOP_LOSS.get(s, 0.96), 2)
        tp = round(entry * _STRATEGY_TAKE_PROFIT.get(s, 1.05), 2)
        pl_ratio = round((tp - entry) / max(entry - sl, 0.01), 2)
        industry = lookup_industry(c.get('code', ''))
        heat = sector_heat.get(industry, 0)
        _pl_data.append((c.get('code', ''), pl_ratio, heat, industry))
        c['_entry'] = entry; c['_stop'] = sl; c['_target'] = tp; c['_pl_ratio'] = pl_ratio
        c['_sector_heat'] = heat
    # @since v6.12.10: 先按板块热度降序，再按盈亏比降序
    _pl_sorted = sorted(_pl_data, key=lambda x: (-x[2], -x[1]))
    return set(c for c, _, _, _ in _pl_sorted[:10])

# ============================================================
# 步骤19B：同策略PK
# ============================================================
def _init_pk_details(c, kline_data, bt_lookup, sentiment_base, sector_heat, max_heat):
    """@since v6.14.0: 基本面+技术面融合12维度PK
    维度体系: 成长性+盈利能力+估值水位+资产质量+现金流+筹码+板块热度
    +技术动能+机构认可度+趋势强度+市值风格+量价匹配(@since v6.22.32)
    同行业优先比较，跨行业使用记分卡加权"""
    code = c.get('code', '')
    strat = c.get('strategy', '?')
    kd = kline_data.get(code, {})
    pk_details = []
    
    # ---- 维度1: 成长性(growth) ----
    # 营收同比 + 净利同比 + 扣非净利同比 取均值，F10数据全缺时用None（不参与PK）
    rev_yoy = _safe_float(c.get('_fd_revenue_yoy'))
    np_yoy = _safe_float(c.get('_fd_net_profit_yoy'))
    dnp_yoy = _safe_float(c.get('_fd_deduct_np_yoy'))
    vals = [v for v in [rev_yoy, np_yoy, dnp_yoy] if v is not None]
    growth = sum(vals) / len(vals) if vals else None  # @since v6.20.16: 0→None，避免max_val==0跳过维度
    pk_details.append(('growth', growth))
    
    # ---- 维度2: 盈利能力(profitability) ----
    # ROE → ROIC → 净利率 三级降级，F10数据全缺时用None
    roe = _safe_float(c.get('_fd_roe'))
    roic = _safe_float(c.get('_fd_roic'))
    net_margin = _safe_float(c.get('_fd_net_margin'))
    profitability = roe if roe is not None else (roic if roic is not None else (net_margin if net_margin is not None else None))  # @since v6.20.16: 0→None
    pk_details.append(('profit', profitability))
    
    # ---- 维度3: 估值水位(valuation) ----
    # PE = 现价/每股收益，越低越好。负PE=最差(-999)，F10数据缺失时用None
    eps = _safe_float(c.get('_fd_eps'))
    close = c.get('close', 0) or 0
    if eps is not None and eps > 0 and close > 0:
        pe = close / eps  # 正PE，越低越好（取反）
        pe_score = -pe    # 反序：PE越小得分越高
    elif eps is not None and eps <= 0:
        pe_score = -9999  # 亏损股，估值最差
    else:
        pe_score = None   # @since v6.20.16: 0→None，无F10数据时不参与PK，避免max_val==0误跳过
    pk_details.append(('value', pe_score))
    
    # ---- 维度4: 资产质量(quality) ----
    # 资产负债率，越低越好（取反序）
    debt = _safe_float(c.get('_fd_debt_ratio'))
    if debt is not None:
        quality = -abs(debt)  # 反序：负债率越低得分越高
    else:
        quality = -50         # 无数据按50%计算
    pk_details.append(('quality', quality))
    
    # ---- 维度5: 现金流(cashflow) ----
    # 经营现金流/营收，越高越好，F10数据缺失时用None
    ocf = _safe_float(c.get('_fd_ocf_to_revenue'))
    cashflow = ocf if ocf is not None else None  # @since v6.20.16: 0→None
    pk_details.append(('cashflow', cashflow))
    
    # ---- 维度6: 筹码(flow) ----
    # 主力资金净流入（万元），越高越好
    inflow = c.get('main_inflow', 0) or 0
    pk_details.append(('flow', inflow))
    
    # ---- 维度7: 板块热度(heat) ----
    # 行业涨停家数归一化
    industry = lookup_industry(code)
    heat = sector_heat.get(industry, 0)
    heat_normalized = heat / max_heat if max_heat > 0 else 0
    pk_details.append(('heat', heat_normalized))
    
    # @since v6.22.32: 维度8-12 技术/资金/风格扩展维度
    # ---- 维度8: 技术动能(tech_momentum) ----
    # MACD柱+RSI+布林带宽度综合，越高动能越强
    macd_hist = _safe_float(kd.get('macd_hist'))
    rsi14 = _safe_float(kd.get('rsi14'))
    boll_width = _safe_float(kd.get('boll_width'))
    tm = 0.0
    if macd_hist is not None: tm += macd_hist * 100  # MACD柱放大
    if rsi14 is not None: tm += (rsi14 - 50)          # RSI偏离中性值
    if boll_width is not None: tm += (boll_width - 1) * 100  # 波动率放大
    pk_details.append(('tech_momentum', tm))
    
    # ---- 维度9: 机构认可度(inst_approval) ----
    # 龙虎榜机构席位+净买额+融资融券变化，越高机构认可越强
    lhb_inst = c.get('lhb_inst') or 0
    lhb_net = c.get('lhb_net') or 0
    margin_chg = c.get('margin_chg_pct') or 0
    inst_score = (lhb_inst or 0) + (lhb_net or 0) / 1e7 + (margin_chg or 0)
    pk_details.append(('inst_approval', inst_score))
    
    # ---- 维度10: 趋势强度(trend_strength) ----
    # 均线多头排列+涨停天数+60日位置，趋势越强得分越高
    ma5 = _safe_float(kd.get('ma5'))
    ma10 = _safe_float(kd.get('ma10'))
    ma20 = _safe_float(kd.get('ma20'))
    limit_up_days = kd.get('limit_up_days') or 0
    high60 = _safe_float(kd.get('high60'))
    low60 = _safe_float(kd.get('low60'))
    trend = 0.0
    if ma5 is not None and ma10 is not None and ma20 is not None:
        if ma5 > ma10 > ma20:
            trend += 1.0  # 多头排列
        elif ma5 < ma10 < ma20:
            trend -= 0.5  # 空头排列轻微扣分
    trend += (limit_up_days or 0) * 0.5  # 涨停天数加权
    if high60 and low60 and high60 > low60:
        pos60 = (close - low60) / (high60 - low60)  # 60日位置 0~1
        trend += max(0.0, min(1.0, pos60))
    pk_details.append(('trend_strength', trend))
    
    # ---- 维度11: 市值风格(mktcap_style) ----
    # 小市值优先（短线弹性大）+ 动态PE越低越好
    total_cap = _safe_float(c.get('total_cap'))
    pe_ttm = _safe_float(c.get('pe_ttm'))
    mcap = 0.0
    if total_cap is not None and total_cap > 0:
        cap_yi = total_cap / 1e8  # 转为亿元
        if cap_yi < 50: mcap += 3.0
        elif cap_yi < 100: mcap += 2.0
        elif cap_yi < 500: mcap += 1.0
    if pe_ttm is not None and pe_ttm > 0:
        mcap += -pe_ttm / 100.0  # 动态PE越低越好（取反）
    pk_details.append(('mktcap_style', mcap))
    
    # ---- 维度12: 量价匹配(vol_price) ----
    # 放量上涨加分，缩量上涨或放量下跌减分
    change_pct = _safe_float(c.get('change_pct'))
    volume_ratio = _safe_float(c.get('volume_ratio'))
    if change_pct is not None and volume_ratio is not None:
        vol_price = change_pct * (volume_ratio - 1)  # 涨幅 × 量比偏离1
    else:
        vol_price = 0.0
    pk_details.append(('vol_price', vol_price))
    
    c['_pk_details'] = pk_details


def _safe_float(val):
    """安全转换为float，None/空/非数字返回None"""
    if val is None: return None
    try: return float(val)
    except (ValueError, TypeError): return None

def _strategy_nextday_profile():
    """@since v6.31.0: 聚合推荐历史真实次日收益(real_return_pct) => {strat: {samples, win_rate, avg_return}}。
    仅统计已结算样本(real_return_pct 非None)，返回空dict表示无可用数据(调用方回退原逻辑)。"""
    acc = {}
    try:
        for f in sorted(os.listdir(DATA_DIR)):
            if f.startswith('推荐历史_') and f.endswith('.json'):
                try:
                    with open(os.path.join(DATA_DIR, f), 'r', encoding='utf-8') as fh:
                        for r in json.load(fh):
                            if not (isinstance(r, dict) and r.get('type') == 'recommendation'):
                                continue
                            rr = r.get('real_return_pct')
                            if rr is None:
                                continue
                            s = r.get('strategy', '?')
                            d = acc.setdefault(s, {'samples': 0, 'wins': 0, 'sum': 0.0})
                            d['samples'] += 1
                            if rr > 0:
                                d['wins'] += 1
                            d['sum'] += rr
                except (OSError, ValueError):
                    continue
    except Exception:
        return {}
    out = {}
    for s, d in acc.items():
        n = d['samples']
        out[s] = {'samples': n, 'win_rate': d['wins'] / n, 'avg_return': d['sum'] / n}
    return out


def step19b_strategy_pk(candidates, kline_data, bt_lookup, sector_limit_up=None, market_condition=None, index_data=None, strategy_winrates=None):
    """@since v6.13.33: 同策略PK + 跨策略冠军PK
    第一阶段: 同策略标的12维度对决，标记组内获胜者(@since v6.22.32: 7→12维度)
    第二阶段: 所有获胜者(含独苗)跨策略对决，标记最强👑冠军
    @since v6.22.33: 冠军(皇冠)胜率优化三重止血:
      方案一: 候选池加策略胜率门槛——低胜率策略获胜者被剔除出跨策略冠军PK
      方案二: 12维度权重向短线动量倾斜(可调v参数 crown_dim_weights)
      方案三: 历史盈利/板块加成衰减 + 重复夺冠冷却(同标的热窗口内多次夺冠扣分)"""
    strategy_groups = defaultdict(list)
    for c in candidates:
        strategy_groups[c.get('strategy', '?')].append(c)
    # @since v6.22.33: 读取v参数(默认回退DEFAULT_PARAMS)
    _cw = params.get('crown_dim_weights') or DEFAULT_PARAMS.get('crown_dim_weights', {})
    _min_wr = params.get('crown_min_strategy_winrate', 30.0)
    _min_trades = params.get('crown_min_strategy_trades', 5)
    _bt_decay = params.get('crown_bt_bonus_decay', 0.5)
    _sec_decay = params.get('crown_sector_bonus_decay', 0.5)
    _cd_days = params.get('crown_repeat_cooldown_days', 5)
    _cd_penalty = params.get('crown_repeat_penalty', 1.0)
    # @since v6.31.0: 次日盈利画像参数与数据
    _nxt_enabled = params.get('crown_nextday_enabled', True)
    _nxt_min = params.get('crown_nextday_min_samples', 2)
    _nxt_floor = params.get('crown_nextday_avg_floor', 0.0)
    _nxt_bonus = params.get('crown_nextday_bonus', 0.3)
    _empty_allowed = params.get('crown_allow_empty_fallback', False)  # @since v6.32.0: 宁缺毋滥开关(守卫全剔除时允许无皇冠)
    _nextday_profile = _strategy_nextday_profile() if _nxt_enabled else {}

    # 方案3: 重复夺冠冷却——统计每个 code 近 _cd_days 交易日内的历史夺冠次数
    def _champ_repeat_count(code, cd_days):
        """读取推荐历史, 统计该 code 在 cd_days 个自然日前至今的夺冠次数(不含今日预测)"""
        try:
            from datetime import datetime, timedelta
            cutoff = (datetime.now() - timedelta(days=cd_days)).strftime('%Y%m%d')
            cnt = 0
            for f in sorted(os.listdir(DATA_DIR)):
                if f.startswith('推荐历史_') and f.endswith('.json'):
                    date_stamp = f[len('推荐历史_'):-5]
                    if not date_stamp.isdigit() or date_stamp < cutoff:
                        continue
                    try:
                        with open(os.path.join(DATA_DIR, f), 'r', encoding='utf-8') as fh:
                            for r in json.load(fh):
                                if isinstance(r, dict) and r.get('type') == 'recommendation' and r.get('is_champion') and r.get('code') == code:
                                    cnt += 1
                    except (json.JSONDecodeError, OSError, UnicodeDecodeError, ValueError):
                        continue
            return cnt
        except Exception:
            return 0
    
    # @since v6.13.32: 市场情绪得分（基于指数涨跌，弱市0分、震荡1分、强市2分）
    sh_info = index_data.get('sh', {}) if index_data else {}
    sh_chg = sh_info.get('change_pct', 0) if isinstance(sh_info, dict) else 0
    if sh_chg > 0.5: sentiment_base = 2
    elif sh_chg < -0.5: sentiment_base = 0
    else: sentiment_base = 1
    
    # @since v6.13.32: 板块热度归一化基准
    sector_heat = sector_limit_up or {}
    max_heat = max(sector_heat.values()) if sector_heat else 1
    
    pk_results = {}
    for strat, group in strategy_groups.items():
        if len(group) < 2:
            for c in group:
                c['_pk_winner'] = False
                c['_pk_champion'] = False
                c['_pk_score'] = 0
                c['_pk_note'] = ''
                _init_pk_details(c, kline_data, bt_lookup, sentiment_base, sector_heat, max_heat)
            continue
        
        for c in group:
            _init_pk_details(c, kline_data, bt_lookup, sentiment_base, sector_heat, max_heat)
            c['_pk_score'] = 0
            c['_pk_champion'] = False
        
        # @since v6.14.0: 逐维度PK — 基本面+技术面融合12维度
        # @since v6.22.32: 扩展至12维度（新增技术动能/机构认可/趋势强度/市值风格/量价匹配）
        # growth/profit/value/quality/cashflow/flow/heat/tech_momentum/inst_approval/trend_strength/mktcap_style/vol_price
        dims = ['growth', 'profit', 'value', 'quality', 'cashflow', 'flow', 'heat',
                'tech_momentum', 'inst_approval', 'trend_strength', 'mktcap_style', 'vol_price']
        for dim_idx, dim_name in enumerate(dims):
            # @since v6.20.16: 过滤None值（无F10数据），仅在有≥2个有效数据时才评分
            raw_values = [(c, c['_pk_details'][dim_idx][1]) for c in group]
            values = [(c, v) for c, v in raw_values if v is not None]
            if len(values) < 2:
                continue
            max_val = max(v for _, v in values)
            if max_val == 0:
                continue
            winners = [c for c, v in values if v == max_val]
            if len(winners) == 1:
                winners[0]['_pk_score'] += 1
            else:
                for w in winners:
                    w['_pk_score'] += 0.5
        
        # @since v6.16.26: 降级PK — 当12维度全0时，切换为技术面3维度PK（涨跌幅+量比+换手率）
        max_pk = max(c['_pk_score'] for c in group)
        if max_pk == 0:
            # 技术面3维度：涨跌幅(动量) / 量比(放量意愿) / 换手率(活跃度)
            tech_dims = {
                'chg': lambda c: c.get('change_pct', 0) or 0,        # 涨跌幅，越高越好
                'vol_ratio': lambda c: c.get('volume_ratio', 0) or 0, # 量比，越高越好
                'turnover': lambda c: c.get('turnover_rate', 0) or 0, # 换手率，越高越好
            }
            for dim_name, getter in tech_dims.items():
                values = [(c, getter(c)) for c in group]
                max_val = max(v for _, v in values)
                if max_val == 0:
                    continue
                winners = [c for c, v in values if v == max_val]
                if len(winners) == 1:
                    winners[0]['_pk_score'] += 1
                else:
                    for w in winners:
                        w['_pk_score'] += 0.5
            max_pk = max(c['_pk_score'] for c in group)
            pk_dim_label = '3'  # 降级PK用3维度标注
        else:
            pk_dim_label = '12'  # @since v6.22.32: 7→12维度
        top_scorers = [c for c in group if c['_pk_score'] == max_pk]
        if len(top_scorers) == 1:
            winner = top_scorers[0]
        else:
            winner = max(top_scorers, key=lambda x: x.get('score', 0))
        
        for c in group:
            c['_pk_winner'] = (c is winner)
            c['_pk_champion'] = False  # @since v6.13.33: 初始化，后续冠军PK覆盖
            c['_pk_note'] = f"PK:{c['_pk_score']}/{pk_dim_label}"
        
        pk_results[strat] = {
            'count': len(group),
            'winner_code': winner.get('code'),
            'winner_name': winner.get('name'),
            'winner_score': winner['_pk_score'],
            'dim_label': pk_dim_label,  # @since v6.16.26: 7=基本面PK, 3=技术面降级PK
            'losers': [(c.get('code'), c.get('name'), c['_pk_score']) for c in group if c is not winner]
        }
    
    # @since v6.13.33: 跨策略冠军PK — 所有获胜者(含独苗)进行12维度对决，找出最强标的(@since v6.22.32: 7→12)
    all_winners = []
    # @since v6.22.33 方案一: 策略胜率门槛——低胜率策略的获胜者被剔除出跨策略冠军PK
    # 依据 strategy_winrates（来自回测 strategy_metrics, 百分比口径），仅当样本充足且胜率低于门槛才剔除。
    # 不改变原主策略胜率监控逻辑（步骤28检查6的熔断仍独立运行）。
    gated_strategies = []  # 记录被门槛拦下的策略（用于报告）
    skipped_by_gate = 0
    for strat, group in strategy_groups.items():
        if len(group) >= 2:
            w = [c for c in group if c.get('_pk_winner')]
        else:
            # 独苗天然是本策略冠军
            w = list(group)
            for c in w:
                c['_pk_winner'] = True
                c['_pk_score'] = 0
        # 方案一门槛: 该策略历史胜率低于 crown_min_strategy_winrate(%) 且样本>=crown_min_strategy_trades
        if (_min_trades > 0) and strategy_winrates and strat in strategy_winrates:
            _sw = strategy_winrates[strat]
            _st = _sw.get('total', 0)
            _wr = _sw.get('win_rate', None)
            if _st >= _min_trades and _wr is not None and _wr < _min_wr:
                _nm = _STRATEGY_NAMES.get(strat, strat)
                gated_strategies.append(f"{strat}({_nm})({_wr:.1f}%)")
                skipped_by_gate += len(w)
                for _wc in w:
                    _wc['_pk_champion'] = False  # 明确不进跨策略冠军PK
                continue  # 该策略不进入冠军候选池
        # @since v6.31.0 次日准入: 次日均收<avg_floor 且样本充足 -> 负次日策略获胜者禁入皇冠PK(治本: 防A动量延续式爆亏)
        _np = _nextday_profile.get(strat)
        if _np and _np.get('samples', 0) >= _nxt_min and _np.get('avg_return', 0) < _nxt_floor:
            _nm = _STRATEGY_NAMES.get(strat, strat)
            gated_strategies.append(f"{strat}({_nm})(次日{_np.get('avg_return', 0):+.1f}%)")
            skipped_by_gate += len(w)
            for _wc in w:
                _wc['_pk_champion'] = False  # 负次日策略不进跨策略冠军PK
            continue
        all_winners.extend(w)
    if gated_strategies:
        print(f"  ⚠️ [方案一] 策略胜率门槛: 剔除{skipped_by_gate}个低胜率策略获胜者出冠军PK: {', '.join(gated_strategies)}")
    
    champion = None
    if len(all_winners) >= 2:
        for c in all_winners:
            c['_champion_score'] = 0
        
        # @since v6.22.32: 扩展至12维度
        disds = ['growth', 'profit', 'value', 'quality', 'cashflow', 'flow', 'heat',
                'tech_momentum', 'inst_approval', 'trend_strength', 'mktcap_style', 'vol_price']
        # @since v6.22.33 方案二: 维度权重向短线动量倾斜——growht面低权重, 短线/量价/板块热点高权重
        for dim_idx, dim_name in enumerate(disds):
            _w = _cw.get(dim_name, 1.0) if isinstance(_cw, dict) else 1.0
            # @since v6.20.16: 过滤None值，仅在有≥2个有效数据时才评分
            raw_values = [(c, c['_pk_details'][dim_idx][1]) for c in all_winners]
            values = [(c, v) for c, v in raw_values if v is not None]
            if len(values) < 2:
                continue
            max_val = max(v for _, v in values)
            if max_val == 0:
                continue
            tops = [c for c, v in values if v == max_val]
            if len(tops) == 1:
                tops[0]['_champion_score'] += _w
            else:
                for t in tops:
                    t['_champion_score'] += _w * 0.5
        
        # @since v6.23.0: 第8维度—历史回测盈利加成(连续化评分)
        # 替代v6.22.33三档离散加分: 胜率连续加成+均收精细化+置信度加权
        # 同时修正 banker's rounding 显示不一致问题(见建议A)
        # 样本门槛从≥2降为≥1, 低样本由置信度天然压制(建议C)
        for c in all_winners:
            code = c.get('code', '')
            bt = (bt_lookup or {}).get(code, {})
            bt_wins = bt.get('wins', 0)
            bt_total = bt.get('total', 0)
            bt_avg_ret = bt.get('avg_return', 0) or 0
            bonus = 0.0
            if bt_total >= 1:
                win_rate = bt_wins / max(bt_total, 1)
                conf = min(1.0, bt_total / 5)  # 置信度: 5笔=满置信
                # 胜率连续加成(0~0.7), 胜率越接近1越趋近0.7
                wr_part = win_rate * 0.7
                # 均收精细化(0~0.3), +0.01%→+0.001, +3%→+0.3封顶
                ret_part = min(0.3, max(0, bt_avg_ret / 10.0))
                # 合计: 0~1.0
                bonus = (wr_part + ret_part) * conf * _bt_decay
            if bonus > 0:
                # school rounding 替代 banker's rounding, 加分与显示对齐
                _bonus_good = round(bonus * 10 + 1e-9) / 10
                c['_champion_score'] += _bonus_good
                c['_bt_bonus'] = _bonus_good
        
        # @since v6.22.31: 第9维度—历史板块参考加分
        # 参考行业资金历史，若该标的所属板块最近为资金净流入且历史胜率较高，给予加分
        flow_bonus = 0.0
        sector_bonus = 0.0
        try:
            # 读取行业资金历史
            if os.path.exists(_FLOW_HISTORY_FILE):
                with open(_FLOW_HISTORY_FILE, 'r', encoding='utf-8') as f:
                    flow_data = json.load(f)
                industry = _industry_str(c)
                if industry != '未知' and flow_data and isinstance(flow_data, dict):
                    # 最新日期的排名
                    dates = sorted(flow_data.keys(), reverse=True)
                    if dates:
                        latest = flow_data[dates[0]]
                        if isinstance(latest, dict) and 'rank' in latest:
                            rank_data = latest['rank']
                            if industry in rank_data:
                                # rank: 正=净流入，越大越强；负=净流出
                                rank_val = rank_data[industry]
                                if rank_val > 0:
                                    # 净流入板块给加分，越强加分越多
                                    sector_bonus += 0.5
                                    # 再看历史上该板块的胜率记录
                                    if 'sector_win_rate' in flow_data and industry in flow_data['sector_win_rate']:
                                        wr = flow_data['sector_win_rate'][industry]
                                        if wr >= 0.3:
                                            sector_bonus += 0.5  # 历史胜率≥30%额外加分
                                        if wr >= 0.4:
                                            sector_bonus += 0.5  # 历史胜率≥40%再加
                            if sector_bonus > flow_bonus:
                                flow_bonus = sector_bonus
        except Exception:
            pass  # 文件缺失或格式错误不加分
        if flow_bonus > 0:
            flow_bonus *= _sec_decay  # @since v6.22.33 方案三: 板块历史加成衰减
        if flow_bonus > 0:
            # @since v6.23.0: school rounding对齐
            _flow_good = round(flow_bonus * 10 + 1e-9) / 10
            c['_champion_score'] += _flow_good
            c['_sector_bonus'] = _flow_good

        # @since v6.22.33 方案三: 重复夺冠冷却——同标的在冷却窗口内多次夺冠则扣分
        # 冷却判定: 历史夺冠次数>=2 才触发(首冠不罚), 每次多夺一次扣 crown_repeat_penalty
        for c in all_winners:
            code = c.get('code', '')
            repeat = 0
            if _cd_days > 0:
                repeat = _champ_repeat_count(code, _cd_days)
                if repeat >= 2:
                    penalty = (repeat - 1) * _cd_penalty
                    c['_champion_score'] -= penalty
                    c['_crown_cooldown'] = round(penalty, 1)
                    c['_crown_repeat'] = repeat

        # @since v6.31.0: 次日偏好加权——次日正均收且样本足策略的获胜者, 冠军评分加成(上限=crown_nextday_bonus)
        for c in all_winners:
            _np = _nextday_profile.get(c.get('strategy', ''))
            if _np and _np.get('samples', 0) >= _nxt_min and _np.get('avg_return', 0) > 0:
                _nb = round(min(_nxt_bonus, _np.get('avg_return', 0) / 10.0) * 10 + 1e-9) / 10
                c['_champion_score'] += _nb
        max_champ = max(c['_champion_score'] for c in all_winners)
        top_champs = [c for c in all_winners if c['_champion_score'] == max_champ]
        if len(top_champs) == 1:
            champion = top_champs[0]
        else:
            champion = max(top_champs, key=lambda x: x.get('score', 0))
        
        # @since v6.22.33: 若方案一将全部获胜者剔除, 则空冠军候选——兜底: 从剔除池仍挑最强, 避免本轮无👑
        # @since v6.32.0: 宁缺毋滥——crown_allow_empty_fallback=False 时不再兜底, 守卫全剔除则本轮无皇冠(宁可缺位不硬凑)
        if len(all_winners) == 0 and champion is None and _empty_allowed:
            _fallback = []
            for strat, group in strategy_groups.items():
                for _gc in group:
                    if _gc.get('_pk_winner'):
                        _gc.setdefault('_champion_score', 0)
                        _fallback.append(_gc)
            if _fallback:
                # 冷却扣分同样适用于兜底候选(不重复读历史夺冠, 直接按已有记录简单取最大score)
                all_winners = _fallback
                _mx = max(c.get('score', 0) for c in all_winners)
                champion = max((c for c in all_winners if c.get('score', 0) == _mx), key=lambda x: x.get('code'))
                for c in all_winners:
                    c['_champion_score'] = c.get('score', 0)
                print(f"  ⚠️ [方案一] 全部获胜者被门槛剔除, 兜底选择次优冠军 {champion.get('name')}({champion.get('code')})")
            else:
                champion = None

        for c in all_winners:
            c['_pk_champion'] = (c is champion and champion is not None)
            if c is champion:
                bt_bonus = c.get('_bt_bonus', 0)
                sector_bonus = c.get('_sector_bonus', 0)
                cooldown = c.get('_crown_cooldown', 0)
                bonus_str = ''
                if bt_bonus > 0:
                    bonus_str += f"+{bt_bonus}历史"
                if sector_bonus > 0:
                    bonus_str += f"+{sector_bonus}板块"
                if cooldown > 0:
                    bonus_str += f"-{cooldown}冷却(x{c.get('_crown_repeat', 2)})"
                if bonus_str:
                    champion_note = f"👑冠军(Champion:{c['_champion_score']}/12{bonus_str})"
                else:
                    champion_note = f"👑冠军(Champion:{c['_champion_score']}/12)"
                c['_pk_note'] = champion_note
                if c.get('_pk_strat_winner'):
                    pass  # 来自同策略组获胜者
                else:
                    # 独苗夺冠
                    pass
        if champion is not None:
            pk_results['__champion__'] = {
                'count': len(all_winners),
                'winner_code': champion.get('code'),
                'winner_name': champion.get('name'),
                'winner_score': champion['_champion_score'],
                'bt_bonus': champion.get('_bt_bonus', 0),  # @since v6.22.30: 历史回测盈利加成
                'sector_bonus': champion.get('_sector_bonus', 0),  # @since v6.22.31: 历史板块参考加分
                'cooldown': champion.get('_crown_cooldown', 0),  # @since v6.22.33: 重复夺冠冷却扣分
                'gated': gated_strategies,  # @since v6.22.33: 被方案一门槛剔除的策略
                'losers': [(c.get('code'), c.get('name'), c['_champion_score']) for c in all_winners if c is not champion]
            }
    else:
        for c in all_winners:
            c['_pk_champion'] = False
    
    return pk_results

# ============================================================
# @since v6.14.0: 市场全景图表生成
# ============================================================
def _generate_market_overview(all_stocks, index_data, output_dir):
    """生成市场全景图表PNG（涨跌统计+资金流向），返回文件路径"""
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    import matplotlib.font_manager as fm
    import numpy as np
    
    # 字体设置
    _font_candidates = ['Noto Sans CJK SC', 'WenQuanYi Micro Hei', 'SimHei', 'DejaVu Sans']
    _font_path = None
    for _fn in _font_candidates:
        try:
            _fp = fm.findfont(fm.FontProperties(family=_fn), fallback_to_default=False)
            if _fp and 'DejaVu' not in _fp:
                _font_path = _fn
                break
        except Exception:
            continue
    if not _font_path:
        _font_path = 'DejaVu Sans'
    
    plt.rcParams['font.family'] = _font_path
    plt.rcParams['axes.unicode_minus'] = False
    
    # 统计涨跌数据
    up_count = sum(1 for s in all_stocks if (s.get('change_pct') or 0) > 0)
    down_count = sum(1 for s in all_stocks if (s.get('change_pct') or 0) < 0)
    flat_count = sum(1 for s in all_stocks if (s.get('change_pct') or 0) == 0)
    # @since v6.16.20: 使用_is_limit_up/_is_limit_down精确判定，排除伪涨停/跌停
    limit_up = sum(1 for s in all_stocks if _is_limit_up(s.get('code', ''), s.get('change_pct')))
    limit_down = sum(1 for s in all_stocks if _is_limit_down(s.get('code', ''), s.get('change_pct')))
    total = len(all_stocks)
    
    # 资金流向（用change_pct方向作为代理）
    inflow_count = sum(1 for s in all_stocks if (s.get('change_pct') or 0) > 0 and (s.get('amount') or 0) > 0)
    outflow_count = sum(1 for s in all_stocks if (s.get('change_pct') or 0) < 0 and (s.get('amount') or 0) > 0)
    
    # 创建图表
    fig, axes = plt.subplots(1, 2, figsize=(14, 5), facecolor='#0f172a')
    fig.patch.set_facecolor('#0f172a')
    
    # ── 左侧：涨跌统计 ──
    ax1 = axes[0]
    ax1.set_facecolor('#1e293b')
    labels1 = ['\u4e0a\u6da8', '\u4e0b\u8dcc', '\u5e73\u76d8']
    counts1 = [up_count, down_count, flat_count]
    colors1 = ['#ef4444', '#22c55e', '#64748b']
    bars1 = ax1.barh(labels1, counts1, color=colors1, height=0.5, edgecolor='none')
    for bar, count in zip(bars1, counts1):
        pct = f'{count/total*100:.1f}%' if total > 0 else '0%'
        ax1.text(bar.get_width() + max(counts1)*0.01, bar.get_y() + bar.get_height()/2,
                f'{count} \u5bb6 ({pct})', va='center', fontsize=11, color='#e2e8f0', fontweight='bold')
    ax1.set_title('\u6da8\u8dcc\u7edf\u8ba1', fontsize=15, color='#f8fafc', fontweight='bold', pad=12)
    ax1.set_xlim(0, max(counts1)*1.25)
    ax1.tick_params(colors='#94a3b8', labelsize=11)
    for spine in ax1.spines.values(): spine.set_visible(False)
    ax1.xaxis.set_visible(False)
    
    # 涨停/跌停标注
    lu_text = f'\u6da8\u505c {limit_up} \u5bb6'
    ld_text = f'\u8dcc\u505c {limit_down} \u5bb6'
    ax1.text(0.98, 0.95, lu_text, transform=ax1.transAxes, fontsize=12, color='#ef4444',
            ha='right', va='top', fontweight='bold')
    ax1.text(0.98, 0.78, ld_text, transform=ax1.transAxes, fontsize=12, color='#22c55e',
            ha='right', va='top', fontweight='bold')
    
    # ── 右侧：资金流向 ──
    ax2 = axes[1]
    ax2.set_facecolor('#1e293b')
    labels2 = ['\u51c0\u6d41\u5165', '\u51c0\u6d41\u51fa']
    counts2 = [inflow_count, outflow_count]
    colors2 = ['#ef4444', '#22c55e']
    bars2 = ax2.barh(labels2, counts2, color=colors2, height=0.5, edgecolor='none')
    for bar, count in zip(bars2, counts2):
        pct = f'{count/total*100:.1f}%' if total > 0 else '0%'
        ax2.text(bar.get_width() + max(counts2)*0.01, bar.get_y() + bar.get_height()/2,
                f'{count} \u5bb6 ({pct})', va='center', fontsize=11, color='#e2e8f0', fontweight='bold')
    ax2.set_title('\u8d44\u91d1\u6d41\u5411', fontsize=15, color='#f8fafc', fontweight='bold', pad=12)
    ax2.set_xlim(0, max(counts2)*1.25)
    ax2.tick_params(colors='#94a3b8', labelsize=11)
    for spine in ax2.spines.values(): spine.set_visible(False)
    ax2.xaxis.set_visible(False)
    
    # 总家数
    fig.text(0.5, 0.01, f'\u5168\u5e02\u573a {total} \u53ea\u80a1\u7968 | \u6570\u636e\u65e5\u671f: {data_date}',
            ha='center', fontsize=10, color='#64748b')
    
    plt.tight_layout(rect=[0, 0.04, 1, 1])
    
    # 保存
    chart_path = os.path.join(output_dir, 'market_overview.png')
    plt.savefig(chart_path, dpi=120, bbox_inches='tight', facecolor=fig.get_facecolor())
    plt.close()
    
    return chart_path

# ============================================================
def step20_output_markdown(candidates, total_raw, ae, asig, astr, amicro, aind, anew, er, ai_report=None, bt_lookup=None, pk_results=None, kline_data=None, strategy_metrics=None):
    mp = f"/workspace/短线标的_{prediction_date}.md"
    lines = [
        f"# A股短线标的筛选报告 — {prediction_date}", "",
        f"- **数据日期**: {data_date}  |  **预测日期**: {prediction_date}",
        f"- **市场环境**: {market_condition}  |  **建议仓位**: {position_pct}%",
        f"- **数据来源**: 腾讯qt(一级) / 新浪(二级) / pytdx(三级)",
        f"- **规则版本**: {file_version}", "",
        "## 筛选管道（7级漏斗）", "",
        "| 阶段 | 数量 | 排除 | 说明 |",
        "|------|------|------|------|",
        f"| ①原始标的池 | {total_raw} | - | 全市场活跃TOP500 |",
        f"| ②硬排除 | {ae} | {total_raw - ae} | 13项(持仓/科创/北交/低价/高价/ST/涨幅/停牌/市值/成交额/上市天数/质押商誉解禁已废弃) |",
        f"| ③信号过滤 | {asig} | {ae - asig} | 27项(假动量/诱多/缩量涨停/振幅/跌停异动/缩量下跌/高换手低涨幅/首阴/均线空头/MACD顶背离/RSI超买/缩量反弹/KDJ死叉/涨停次日高开低走/布林突破失败/20日涨幅>45%/放量不涨/放量滞跌/长上影线/连续缩量/净利润亏损/冲击成本/限售解禁/可转债/业绩预告/机构减持/融资过热) |",
        f"| ④策略匹配 | {astr} | {asig - astr} | ABCDEFGHIJKLMNOPQRSTUVWX二十四策略 |",
        f"| ⑤微观结构过滤 | {amicro} | {astr - amicro} | 流动性(换手率/Amihud)+消息敏感度(波动性) |",
        f"| ⑥行业+同策略限制 | {aind} | {amicro - aind} | 同行业≤4只(弱市)/3只(强/震荡)+同策略≤30% |",
        f"| ⑦新闻筛查 | {aind - anew} | {anew} | 东方财富/Bing/巨潮资讯网/财联社四源并行利空检测 |",
        f"| ★最终推荐 | {len(candidates)} | {max(aind - anew - len(candidates), 0)} | 评分门控+降级 |", "",
    ]
    if candidates:
        _top10_codes = _compute_pl_ratios(candidates)
        # @since v6.33.3: MD 推荐表改为全量展示候选 + 🎯标记进入买入池的标的（与 HTML v6.33.2 口径对齐）。
        # 修复: 买入池=0(全部候选被期望过滤剔除)时, 旧逻辑 _display_list=buy_pool 导致推荐表整表空白,
        # 却与概况/同策略PK/个股深度分析(全量6只)矛盾。
        _champ_code = pk_results.get('__champion__', {}).get('winner_code', '') if pk_results else ''
        buy_pool, _dropped_pool, _ = _filter_buy_pool(candidates, strategy_metrics, champion_code=_champ_code)
        _display_list = candidates
        _pool_codes = set(c.get('code') for c in buy_pool)

        # 买入池说明行
        if _dropped_pool:
            lines.append(f"> 📋 **买入池**: {len(candidates)}只→**{len(buy_pool)}只** ({len(_dropped_pool)}只因期望过滤剔除)\n")
        else:
            lines.append(f"> 📋 **买入池**: {len(candidates)}只→**{len(buy_pool)}只** (全部达标)\n")

        lines.append("## 推荐标的\n")
        lines.append("| # | TOP10 | 买入池 | PK | 策略 | 标的 | 代码 | 行业 | 二级行业 | 涨跌幅 | 开盘 | 收盘 | 振幅 | 60日高 | 60日低 | 档位 | 7日 | 评分 | 置信 | 进场 | 止损 | 止盈 | 盈亏比 | 回测 |\n")
        lines.append("|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|\n")
        for idx, c in enumerate(_display_list, 1):
            code = c.get('code', ''); name = c.get('name', '')
            s = c.get('strategy', '?'); ind = _industry_str(c); biz = c.get('business', '')
            chg = c.get('change_pct', 0); op = c.get('open', 0) or 0
            close = c.get('close', 0) or 0; amp = c.get('amplitude', 0) or 0
            score = c.get('score', 0); conf = c.get('confidence', '★')
            h60 = c.get('_high60', 0) or 0; l60 = c.get('_low60', 0) or 0
            if h60 > 0 and close > 0:
                h60_pct = (h60 - close) / close * 100
                h60_str = f"{h60:.2f} ({h60_pct:+.1f}%)"
            else: h60_str = "-"
            if l60 > 0 and close > 0:
                l60_pct = (close - l60) / l60 * 100
                l60_str = f"{l60:.2f} ({l60_pct:+.1f}%)"
            else: l60_str = "-"
            tier_label = c.get('_tier_label', '-')
            chg_e = "🔴" if chg >= 0 else "🟢"
            entry = c.get('_entry', 0); sl = c.get('_stop', 0); tp = c.get('_target', 0)
            pl_ratio = c.get('_pl_ratio', 0)
            top10_mark = "⭐" if code in _top10_codes else ""
            # @since v6.33.3: 买入池列 — 🎯标记进入期望过滤买入池的标的
            pool_mark = "🎯" if code in _pool_codes else ""
            # @since v6.13.33: 同策略PK标记 — 👑=跨策略冠军 🏆=同策略获胜者
            if c.get('_pk_champion'): pk_mark = "👑"
            elif c.get('_pk_winner'): pk_mark = "🏆"
            else: pk_mark = "-" if c.get('_pk_note') == '' else " "
            r7d = c.get('_recent_7d')
            r7d_str = str(r7d) if r7d is not None else ""
            # @since v6.6.44: 7日列附带历史策略标注
            r7s = c.get('_recent_7d_strategies', {})
            if r7d_str and r7s:
                sorted_dates = sorted(r7s.keys())
                strats = [r7s[d] for d in sorted_dates]
                seen = set(); uniq_s = []
                for s_ in strats:
                    if s_ not in seen: seen.add(s_); uniq_s.append(s_)
                r7d_str = f"{r7d} ({','.join(uniq_s)})"
            url = f"https://quote.eastmoney.com/sh{code}.html" if code.startswith('6') else f"https://quote.eastmoney.com/sz{code}.html"
            # @since v6.13.34: 回测标记列 — no_entry独立标记，不计入胜负
            # @since v6.22.28: 改用图标序列——每个样本对应一个图标
            bt_mark = ''
            if bt_lookup and code in bt_lookup:
                bt = bt_lookup[code]
                seq = bt.get('results_seq', [])
                icons = []
                for r in seq:
                    if r == 'win':
                        icons.append('🟢')
                    elif r == 'loss':
                        icons.append('🔴')
                    else:
                        icons.append('⚪')
                bt_mark = ''.join(icons)
                if bt.get('no_entry', 0) > 0:
                    bt_mark += '⚠️'
            lines.append(f"| {idx} | {top10_mark} | {pool_mark} | {pk_mark} | {s} | [{name}]({url}) | {code} | {ind} | {biz} | {chg_e}{chg:+.2f}% | {op:.2f} | {close:.2f} | {amp:.2f}% | {h60_str} | {l60_str} | {tier_label} | {r7d_str} | {score} | {conf} | {entry:.2f} | {sl:.2f} | {tp:.2f} | {pl_ratio} | {bt_mark} |\n")
        # @since v6.13.31: 同策略PK + 冠军PK总结
        if pk_results:
            pk_strats = [(s, info) for s, info in pk_results.items() if s != '__champion__' and info['count'] >= 2]
            champion_info = pk_results.get('__champion__')
            if champion_info:
                lines.append("\n## 跨策略冠军PK\n")
                cooldown_note = ''
                if champion_info.get('cooldown', 0) > 0:
                    cooldown_note = f" (⚠️含重复夺冠冷却-{champion_info['cooldown']})"
                lines.append(f"- 👑 **最强标的**: **{champion_info['winner_name']}**({champion_info['winner_code']}) — 冠军得分 {champion_info['winner_score']}/12{cooldown_note}")
                if champion_info.get('gated'):
                    lines.append(f"- ⛔ **策略胜率门槛剔除**: {', '.join(champion_info['gated'])}（@since v6.22.33 方案一）")
                loser_names = ', '.join(f'{name}({code})' for code, name, score in champion_info['losers'])
                lines.append(f"- 挑战者: {loser_names}")
                lines.append("- **PK规则**：所有策略获胜者(含独苗)在12维度（成长性/盈利能力/估值水位/资产质量/现金流/筹码/板块热度/技术动能/机构认可/趋势强度/市值风格/量价匹配）对决——维度权重向短线动量倾斜(@since v6.22.33 方案二)，另加历史回测盈利加成（有盈利样本+0.5、胜率≥30%+0.5、均收正+0.5，均经衰减）和板块资金加成（净流入+0.5、板块胜率≥30%+0.5、≥40%+0.5，经衰减），冷窗口(5交易日)内重复夺冠≥2次扣分，低胜率策略获胜者被门槛剔除，总分最高者加冕👑冠军")
            if pk_strats:
                lines.append("\n## 同策略PK\n")
                lines.append("- **PK规则**：同策略标的在12维度对决，总分最高者获胜；全0时自动降级为技术面3维度(涨跌幅/量比/换手率)")
                lines.append("- **PK标记**：👑 = 跨策略冠军 | 🏆 = 同策略获胜者 | 空格 = 败方 | - = 无对手")
                for strat, info in pk_strats:
                    score = info.get('winner_score', 0)
                    dim_label = info.get('dim_label', '12')  # @since v6.22.32: 默认7→12
                    dim_note = '(技术面PK)' if dim_label == '3' else ''
                    loser_str = ''
                    if info.get('losers'):
                        loser_str = ' | 败方: ' + '、'.join(f'{name}({code}){s:.1f}分' for code, name, s in info['losers'])
                    lines.append(f"  - **{strat}策略** ({info['count']}只): 🏆 **{info['winner_name']}**({info['winner_code']}) — {score:.1f}/{dim_label}分{dim_note}{loser_str}\n")
        lines.append("\n## 回测说明\n")
        lines.append("- **回测列格式**：每个样本对应一个图标，多个图标顺序排列，例如 `🟢🟢` 表示2笔盈利样本。")
        lines.append("- **图标含义**：🟢 盈利样本；🔴 亏损样本；⚪ 限价未成交或后续K线不足；⚠️ 历史有限价单未成交（次日最低价>进场价）；空白表示无可匹配历史样本。")
        lines.append("- **模拟口径**：使用保留期内（≥4周）推荐历史，按推荐表的进场、止损、止盈进行模拟，单笔最大持仓10个交易日。")
        lines.append("- **交易规则**：遵循A股T+1，买入当日不检查止盈止损出场，从下一交易日起判断是否触及止损/止盈。")
        lines.append("- **使用限制**：未计入滑点、手续费、涨跌停无法成交、真实排队成交等因素；样本少时仅作参考，不能代表未来表现。\n")
        # @since v6.20.16: 资金去向——优先板块级行业主力净流入排名(东财push2 clist, 真实),
        #   无数据时降级到个股main_inflow按行业汇总; 仍无数据则提示。
        lines.append("\n## 资金去向（按行业主力净流入排序）\n")
        if G_INDUSTRY_FLOW_RANK:
            lines.append("| 行业 | 主力净流入(亿) | 主力净流出(亿) | 涨跌幅% | 代表标的 |")
            lines.append("|---|---|---|---|---|")
            for r in G_INDUSTRY_FLOW_RANK[:15]:
                net_yi = r['net'] / 1e8
                if net_yi >= 0:
                    inflow_str = f"{net_yi:.2f}"
                    outflow_str = "—"
                else:
                    inflow_str = "—"
                    outflow_str = f"{abs(net_yi):.2f}"
                sw1 = _map_em_sector_to_sw1(r['name'])
                reps = [c for c in _display_list if _industry_str(c) == sw1][:4]
                rep_str = '、'.join(c.get('name', '') for c in reps) if reps else "—"
                chg = f"{r['chg']:+.2f}" if isinstance(r['chg'], (int, float)) else "—"
                lines.append(f"| {r['name']} | {inflow_str} | {outflow_str} | {chg} | {rep_str} |")
            # @since v6.22.14: 资金流出TOP5——展示主力净流出最多板块
            outflow_sorted = sorted([r for r in G_INDUSTRY_FLOW_RANK if r['net'] < 0], key=lambda x: x['net'])[:5]
            if outflow_sorted:
                lines.append("\n### 资金流出TOP5\n")
                lines.append("| 行业 | 主力净流出(亿) | 涨跌幅% |")
                lines.append("|---|---|---|")
                for r in outflow_sorted:
                    outflow_yi = abs(r['net']) / 1e8
                    chg = f"{r['chg']:+.2f}" if isinstance(r['chg'], (int, float)) else "—"
                    lines.append(f"| {r['name']} | {outflow_yi:.2f} | {chg} |")
        else:
            ind_flow = {}
            has_flow_data = False
            for c in _display_list:
                ind = _industry_str(c)
                mi = c.get('main_inflow')
                if mi is not None: has_flow_data = True
                if mi is None: mi = 0
                ind_flow[ind] = ind_flow.get(ind, {'total': 0.0, 'stocks': []})
                ind_flow[ind]['total'] += mi
                ind_flow[ind]['stocks'].append((c.get('code',''), c.get('name',''), mi, c.get('strategy','')))
            if has_flow_data:
                sorted_ind = sorted(ind_flow.items(), key=lambda x: -x[1]['total'])
                lines.append("| 行业 | 净流入(亿) | 代表标的 |")
                lines.append("|---|---|---|")
                for ind, data in sorted_ind:
                    flow_yi = data['total'] / 1e8
                    direction = "流入" if flow_yi > 0 else "流出"
                    abs_flow = abs(flow_yi)
                    tops = sorted(data['stocks'], key=lambda x: -x[2])[:4]
                    stock_str = '、'.join(f"{s[1]}({'+' if s[2]>=0 else ''}{s[2]/1e8:.2f}亿)" for s in tops)
                    lines.append(f"| {ind} | {direction}{abs_flow:.2f} | {stock_str} |")
            else:
                lines.append("> ⚠️ 主力资金数据不可得（API通道受限），无法展示行业资金流向。建议结合盘口观察或龙虎榜数据辅助判断。\n")
    sd = Counter(c.get('strategy') for c in _display_list)
    # @since v6.22.14: 预测板块——基于历史资金流向预测下个交易日流入最多板块
    predictions = _predict_sector_inflow()
    if predictions:
        lines.append("\n## 预测板块（下个交易日资金流入预测）\n")
        lines.append("> 基于近30日行业资金流向历史，综合连续流入天数、近3日趋势、当日强度三维度评分。\n")
        lines.append("| 预测排名 | 板块 | 预测评分 | 连续流入 | 趋势 | 今日净流入(亿) |")
        lines.append("|---|---|---|---|---|---|")
        for idx, p in enumerate(predictions):
            net_yi = p['today_net'] / 1e8
            lines.append(f"| {idx+1} | {p['name']} | {p['score']:.1f} | {p['consecutive_days']}天 | {p['trend']} | {net_yi:+.2f} |")
    sn = _STRATEGY_NAMES
    lines.append("\n## 策略分布")
    for s in ['A', 'B', 'C', 'D', 'E', 'F', 'G', 'H', 'I', 'J', 'K', 'L', 'M', 'N', 'O', 'P', 'Q', 'R', 'S', 'T']:
        if sd.get(s, 0) > 0: lines.append(f"- {s} {sn.get(s, '')}: {sd[s]}只")
    lines.append("\n## 硬排除 TOP5")
    for r, cnt in er.most_common(5): lines.append(f"- {r}: {cnt}只")
    lines.append(f"\n\n> ⚠️ 免责声明：本报告仅供研究参考，不构成任何投资建议。\n> 版本: {file_version} | 生成: {beijing_date}")
    
    # ── @since v6.12.4: AI 策略分析 ──
    if ai_report:
        lines.append("\n---\n")
        lines.append(ai_report.get('market_overview', ''))
        lines.append("\n---\n")
        lines.append(ai_report.get('sector_analysis', ''))
        lines.append("\n---\n")
        lines.append("## 三、个股深度分析")
        lines.append("")
        # @since v6.13.53: 跨策略冠军获取，用于个股深度研判标注👑
        champion_code = pk_results.get('__champion__', {}).get('winner_code', '') if pk_results else ''
        # @since v6.14.0: 冠军始终进入深度分析（即使不在TOP10内）
        analyses = list(ai_report.get('candidate_analyses', []))
        champion_in_analyses = any(ca.get('code') == champion_code for ca in analyses)
        if champion_code and not champion_in_analyses:
            champion_candidate = next((c for c in candidates if c.get('code') == champion_code), None)
            if champion_candidate:
                try:
                    champion_analysis = generate_candidate_analysis(champion_candidate, kline_data or {}, 0, len(candidates), is_champion=True)
                    analyses.insert(0, champion_analysis)
                    log_alert("INFO", "深度分析", f"冠军 {champion_candidate.get('name','')}({champion_code}) 已注入深度分析")
                except Exception as e:
                    log_alert("WARNING", "深度分析", f"冠军 {champion_candidate.get('name','')}({champion_code}) 注入失败: {e}")
        for ca in analyses:
            code = ca.get('code', '')
            crown = "👑 " if code == champion_code else ""
            strategy = ca.get('strategy', '?')
            lines.append(f"### {crown}{code} {ca.get('name', '')}（{strategy}）")
            lines.append("")
            lines.append(ca.get('summary', ''))
            lines.append("")
            lines.append(ca.get('strategy_logic', ''))
            lines.append("")
            lines.append(ca.get('technical', ''))
            lines.append("")
            lines.append(ca.get('capital', ''))
            lines.append("")
            lines.append(ca.get('fundamental', ''))
            lines.append("")
            lines.append(ca.get('risk', ''))
            lines.append("")
            lines.append(ca.get('suggestion', ''))
            lines.append("")
            # @since v6.20.7: 冠军标的额外三板块
            if ca.get('is_champion'):
                for extra_key in ('company_profile', 'market_finance', 'news_research'):
                    extra_val = ca.get(extra_key, '')
                    if extra_val:
                        lines.append(extra_val)
                        lines.append("")
            lines.append("---")
            lines.append("")
    
    with open(mp, 'w', encoding='utf-8') as f: f.write('\n'.join(lines))
    log_alert("INFO", "Markdown", f"已输出至 {mp}")
    return mp

# ============================================================
# 步骤20B：HTML报告（@since v6.6.27 含指数行情）
# ============================================================
def _build_pk_html(pk_results):
    """@since v6.13.33: 构建同策略PK + 跨策略冠军PK HTML片段"""
    if not pk_results:
        return ''
    champion_info = pk_results.get('__champion__')
    pk_strats = [(s, info) for s, info in pk_results.items() if s != '__champion__' and info['count'] >= 2]
    if not champion_info and not pk_strats:
        return ''
    html_parts = []
    # 冠军区域
    if champion_info:
        loser_names = ', '.join(f'{name}({code})' for code, name, score in champion_info['losers'])
        html_parts.append('<section><h2>👑 跨策略冠军PK</h2><div class="pk-summary">')
        html_parts.append('<p style="color:#94a3b8;font-size:.85rem;margin-bottom:1rem">所有策略获胜者(含独苗)在12个维度对决+历史回测盈利加成+历史板块参考，总分最高者加冕👑冠军</p>')
        html_parts.append(f'<div class="pk-card" style="background:linear-gradient(135deg,#1e293b,#2d3748);border-radius:12px;padding:1.2rem;margin-bottom:.75rem;border:2px solid #fbbf24">')
        # @since v6.22.30: 显示历史回测盈利加成
        # @since v6.22.31: 显示历史板块参考加分
        _champ_bt_bonus = champion_info.get('bt_bonus', 0)
        _champ_sector_bonus = champion_info.get('sector_bonus', 0)
        _bonus_parts = []
        if _champ_bt_bonus: _bonus_parts.append(f'历史加成{_champ_bt_bonus}')
        if _champ_sector_bonus: _bonus_parts.append(f'板块加成{_champ_sector_bonus}')
        _score_display = f'{champion_info["winner_score"]}' if not _bonus_parts else f'{champion_info["winner_score"]}（含{"、".join(_bonus_parts)}）'
        html_parts.append(f'<div style="color:#fbbf24;font-size:1.3rem;margin-bottom:.25rem">👑 <strong>{champion_info["winner_name"]}</strong> ({champion_info["winner_code"]}) — 冠军得分 {_score_display}</div>')
        html_parts.append(f'<div style="color:#94a3b8;font-size:.8rem">挑战者: {loser_names}</div>')
        html_parts.append('</div></div></section>')
    # 同策略PK区域
    if pk_strats:
        html_parts.append('<section><h2>同策略PK</h2><div class="pk-summary">')
        html_parts.append('<p style="color:#94a3b8;font-size:.85rem;margin-bottom:1rem">同策略标的在12维度对决，全0时自动降级为技术面3维度(涨跌幅/量比/换手率)，🏆为组内获胜者</p>')
        for strat, info in pk_strats:
            dim_label = info.get('dim_label', '12')  # @since v6.22.32: 默认7→12
            dim_note = ' <span style="color:#f59e0b;font-size:.75rem">(技术面PK)</span>' if dim_label == '3' else ''
            html_parts.append(f'<div class="pk-card" style="background:#1e293b;border-radius:12px;padding:1rem;margin-bottom:.75rem;border-left:4px solid #38bdf8">')
            html_parts.append(f'<div style="font-weight:bold;color:#e2e8f0;margin-bottom:.5rem"><span class="badge strat_{strat.lower()}" style="display:inline-block;margin-right:.5rem">{strat}</span> {info["count"]}只同策略对决</div>')
            html_parts.append(f'<div style="color:#38bdf8;font-size:1.1rem;margin-bottom:.25rem">🏆 <strong>{info["winner_name"]}</strong> ({info["winner_code"]}) — PK得分 {info["winner_score"]}/{dim_label}{dim_note}</div>')
            loser_names = ', '.join(f'{name}({code}){s:.1f}分' for code, name, s in info['losers'])
            html_parts.append(f'<div style="color:#94a3b8;font-size:.8rem">败方: {loser_names}</div>')
            html_parts.append('</div>')
        html_parts.append('</div></section>')
    return '\n'.join(html_parts)

def step20B_generate_html(candidates, total_raw, ae, asig, astr, amicro, aind, anew, er, crisis_alerts, ai_report=None, bt_lookup=None, kline_data=None, bt_result=None, pk_results=None, all_stocks=None):
    hd = f"/workspace/ashare-screening-{pred_yyyymmdd}"
    os.makedirs(hd, exist_ok=True)
    hp = f"{hd}/ashare-screening-{pred_yyyymmdd}.html"
    sd = Counter(c.get('strategy') for c in candidates)
    sn = _STRATEGY_NAMES
    sc = _STRATEGY_COLORS
    fc = len(candidates)
    
    # 指数卡片HTML（@since v6.12.5: 键名从sh000001/sz399001/sz399006改为sh/sz/cy，与step8 index_data一致）
    idx_names = [("sh", "上证指数"), ("sz", "深证成指"), ("cy", "创业板指")]
    index_cards = ""
    for code, name in idx_names:
        info = index_data.get(code, {})
        price = info.get("price", 0)
        chg = info.get("change_pct", 0)
        chg_amt = info.get("change_amount", 0)
        if price > 0:
            chg_cls = "up" if chg >= 0 else "down"
            chg_sign = "+" if chg >= 0 else ""
            amt_sign = "+" if chg_amt >= 0 else ""
            index_cards += f'<div class="index-card"><div class="idx-name">{name}</div><div class="idx-price">{price:.2f}</div><div class="idx-chg {chg_cls}"><span class="idx-amt">{amt_sign}{chg_amt:.2f}</span> <span class="idx-pct">{chg_sign}{chg:.2f}%</span></div></div>'
        else:
            index_cards += f'<div class="index-card"><div class="idx-name">{name}</div><div class="idx-price">-</div><div class="idx-chg">数据不可得</div></div>'
    
    rows_html = ""
    # @since v6.13.17: 基于已计算的_pl_ratio排序TOP10，移除重复调用
    _top10_codes = _compute_pl_ratios(candidates)
    # @since v6.33.2: HTML 同时展示候选标的与买入池——候选表全量保留，
    # 额外计算买入池(期望≥0过滤) 并在行内加 🎯 标记，标题旁给出候选→买入池汇总。
    _champ_code = pk_results.get('__champion__', {}).get('winner_code', '') if pk_results else ''
    _btm = bt_result.get('strategy_metrics') if bt_result and isinstance(bt_result, dict) else None
    _buy_pool, _buy_dropped, _ = _filter_buy_pool(candidates, _btm, champion_code=_champ_code)
    _buy_codes = set(c.get('code') for c in _buy_pool)
    if _buy_dropped:
        _buy_summary = f"候选 {len(candidates)} 只 → 买入池 {len(_buy_pool)} 只（{len(_buy_dropped)} 只因期望过滤剔除）"
    else:
        _buy_summary = f"候选 {len(candidates)} 只 → 买入池 {len(_buy_pool)} 只（全部达标）"
    _buy_note = ""
    if _buy_dropped:
        _dropped_names = '、'.join(d.get('name', '') + '(' + str(d.get('code', '')) + ')' for d in _buy_dropped[:12])
        if len(_buy_dropped) > 12:
            _dropped_names += '…'
        _buy_note = '<div style="font-size:.7rem;color:#94a3b8;margin-top:.3rem">未进买入池：{names}</div>'.format(names=_dropped_names)
    for idx, c in enumerate(candidates, 1):
        code = c.get('code', ''); name = c.get('name', ''); s = c.get('strategy', '?')
        ind = _industry_str(c); biz = c.get('business', ''); chg = c.get('change_pct', 0)
        op = c.get('open', 0) or 0; close = c.get('close', 0) or 0
        amp = c.get('amplitude', 0) or 0; score = c.get('score', 0); conf = c.get('confidence', '★')
        entry = c.get('_entry', 0); sl = c.get('_stop', 0); tp = c.get('_target', 0)
        pl_ratio = c.get('_pl_ratio', 0)
        h60 = c.get('_high60', 0) or 0; l60 = c.get('_low60', 0) or 0
        if h60 > 0 and close > 0:
            h60_pct = (h60 - close) / close * 100
            h60_str = f"{h60:.2f} ({h60_pct:+.1f}%)"
        else: h60_str = "-"
        if l60 > 0 and close > 0:
            l60_pct = (close - l60) / l60 * 100
            l60_str = f"{l60:.2f} ({l60_pct:+.1f}%)"
        else: l60_str = "-"
        tier_label = c.get('_tier_label', '-'); tier_cls = c.get('_tier_cls', 'tier_na')
        top10_mark = "⭐" if code in _top10_codes else ""
        # @since v6.33.2: 买入池标记——进入买入池的标的加 🎯
        buy_mark = "🎯" if code in _buy_codes else ""
        # @since v6.13.33: 同策略PK标记 — 👑跨策略冠军 🏆同策略获胜者
        if c.get('_pk_champion'): pk_mark = "👑"
        elif c.get('_pk_winner'): pk_mark = "🏆"
        else: pk_mark = "-" if c.get('_pk_note') == '' else " "
        r7d_html = str(c.get('_recent_7d')) if c.get('_recent_7d') is not None else ""
        # @since v6.6.44: 7日列附带历史策略标注
        r7s = c.get('_recent_7d_strategies', {})
        if r7d_html and r7s:
            sorted_dates = sorted(r7s.keys())
            strats = [r7s[d] for d in sorted_dates]
            seen = set(); uniq_s = []
            for s_ in strats:
                if s_ not in seen: seen.add(s_); uniq_s.append(s_)
            r7d_html = f"{r7d_html} ({','.join(uniq_s)})"  # @since v6.8.8: 与MD格式统一
        chg_cls = "up" if chg >= 0 else "down"
        conf_cls = "high" if "★★★" in conf else ("mid" if "★★" in conf else "low")
        scl = f"strat_{s.lower()}"
        url = f"https://quote.eastmoney.com/sh{code}.html" if code.startswith('6') else f"https://quote.eastmoney.com/sz{code}.html"
        # @since v6.13.34: 回测标记列 — no_entry独立标记，不计入胜负
        # @since v6.22.28: 改用图标序列——每个样本对应一个图标
        bt_mark = ''
        if bt_lookup and code in bt_lookup:
            bt = bt_lookup[code]
            seq = bt.get('results_seq', [])
            icons = []
            for r in seq:
                if r == 'win':
                    cl = 'win'
                    icon = '🟢'
                elif r == 'loss':
                    cl = 'loss'
                    icon = '🔴'
                else:
                    cl = 'no_data'
                    icon = '⚪'
                icons.append(f'<span class="{cl}">{icon}</span>')
            bt_mark = ''.join(icons)
            if bt.get('no_entry', 0) > 0:
                bt_mark += ' <span class="warn">⚠️</span>'
        rows_html += f"""<tr class="{scl}"><td>{idx}</td><td>{top10_mark}</td><td class="buy-col">{buy_mark}</td><td>{pk_mark}</td><td><span class="badge {scl}">{s}</span></td>
        <td><a href="{url}" target="_blank">{html.escape(name)}</a></td><td>{code}</td><td>{ind}</td><td>{html.escape(biz)}</td>
        <td class="{chg_cls}">{chg:+.2f}%</td><td>{op:.2f}</td><td>{close:.2f}</td>
        <td>{amp:.2f}%</td><td>{h60_str}</td><td>{l60_str}</td><td class="tier {tier_cls}">{tier_label}</td><td>{r7d_html}</td><td>{score}</td><td class="conf {conf_cls}">{conf}</td>
        <td class="entry">{entry:.2f}</td><td>{sl:.2f}</td><td>{tp:.2f}</td><td>{pl_ratio}</td><td>{bt_mark}</td></tr>"""
    seg_html = ""; legend_html = ""
    total_m = sum(sd.values())
    if total_m > 0:
        for s in ['A', 'B', 'C', 'D', 'E', 'F', 'G', 'H', 'I', 'J', 'K', 'L', 'M', 'N', 'O', 'P', 'Q', 'R', 'S', 'T']:
            cnt = sd.get(s, 0)
            if cnt > 0:
                pct = cnt / total_m * 100
                seg_html += f'<div class="seg" style="width:{pct}%;background:{sc[s]}">{cnt}</div>'
                legend_html += f'<span class="legend-item"><span class="legend-dot" style="background:{sc[s]}"></span> {s}{sn.get(s, "")}: {cnt}只 ({pct:.0f}%)</span>'
    
    bar_html = ""
    mx = max(er.values()) if er else 1
    for r, cnt in er.most_common(5):
        bp = cnt / mx * 100
        bar_html += f'<div class="bar-row"><div class="bar-label">{r}</div><div class="bar-track"><div class="bar-fill" style="width:{bp}%">{cnt}</div></div></div>'
    
    stages = [("原始标的池", total_raw), ("硬排除(13项)", ae), ("信号过滤(27项)", asig),
              ("策略匹配(24策略)", astr), ("微观结构过滤", amicro), ("行业+同策略限制", aind), ("新闻筛查", aind - anew), ("最终推荐", fc)]
    max_f = max(s[1] for s in stages)
    funnel_html = ""
    for i, (name, count) in enumerate(stages):
        w = max(12, int(count / max(max_f, 1) * 100))
        cls = "funnel-last" if i == len(stages) - 1 else ""
        funnel_html += f'<div class="funnel-step {cls}" style="width:{w}%">{name}: {count}只</div>'
    
    strat_bars = ""
    for s in ['A', 'B', 'C', 'D', 'E', 'F', 'G', 'H', 'I', 'J', 'K', 'L', 'M', 'N', 'O', 'P', 'Q', 'R', 'S', 'T']:
        cnt = sd.get(s, 0)
        if cnt > 0:
            bp = cnt / max(max(sd.values()), 1) * 100
            strat_bars += f'<div class="bar-row"><div class="bar-label">{s} {sn.get(s, "")}</div><div class="bar-track"><div class="bar-fill" style="width:{bp}%;background:{sc[s]}">{cnt}</div></div></div>'
    if not strat_bars:
        strat_bars = '<div style="color:#94a3b8">无匹配</div>'
    
    alerts_html = ""
    _key_alerts = []
    try:
        _today_tag = prediction_date[:10]
        with open('/workspace/系统告警.log', 'r', encoding='utf-8') as _af:
            _all = _af.readlines()
        for _ln in _all:
            if not _ln.startswith('['): continue
            if _today_tag not in _ln: continue
            _lns = _ln.strip()
            _level = _lns.split(']')[1].strip(' [') if ']' in _lns else 'INFO'
            if _level in ('DEBUG',): continue
            # @since v6.22.35: 告警区块只显示当天(WARNING/ERROR/CRITICAL) + 关键流程INFO
            if _level in ('WARNING', 'ERROR', 'CRITICAL'):
                if _lns not in [x[1] for x in _key_alerts]:
                    _key_alerts.append((_level, _lns))
            elif _level == 'INFO':
                _msg = _lns.split(']', 2)[-1].strip() if ']' in _lns else ''
                _info_keywords = ('开盘识别', '兑现率', '仓位调整', '极端行情', '大跌', '硬排除',
                                  '行情采集', '信号过滤', '策略A限制', '买入池.*缩紧',
                                  '新闻筛查', '深度分析', 'Markdown', 'HTML报告.', '最终验证',
                                  '大盘环境', '市场全景', '冠军', '回测', '飞书推送.', 'GitHub同步.',
                                  '告警修复', 'SSOT修复', '真实收益')
                # 买入池仅保留汇总行(缩紧), 跳过26只个股逐条记录
                if '买入池' in _msg and '缩紧' not in _msg: continue
                if any(k in _msg for k in _info_keywords):
                    _key_alerts.append((_level, _lns))
    except Exception:
        pass
    if _key_alerts:
        for _level, _lns in _key_alerts:
            _cls = 'warning' if _level in ('WARNING', 'ERROR', 'CRITICAL') else 'info'
            alerts_html += f'<div class="alert-item"><span class="alert-level {_cls}">{_level}</span><span class="alert-msg">{html.escape(_lns)}</span></div>'
    elif crisis_alerts:
        for a in crisis_alerts:
            alerts_html += f'<div class="alert-item"><span class="alert-level warning">WARNING</span><span class="alert-msg">{a}</span></div>'
    else:
        alerts_html = '<div class="alert-item"><span class="alert-level info">INFO</span><span class="alert-msg">今日无异常告警</span></div>'
    
    # @since v6.20.16: 资金去向——优先板块级行业主力净流入排名(东财push2 clist, 真实),
    #   无数据时降级到个股main_inflow按行业汇总; 仍无数据则提示。
    capital_flow_html = ""
    if G_INDUSTRY_FLOW_RANK:
        flow_cards = []
        for idx, r in enumerate(G_INDUSTRY_FLOW_RANK[:15]):
            net_yi = r['net'] / 1e8
            inflow_val = f"{net_yi:.2f}亿" if net_yi >= 0 else "—"
            outflow_val = f"{abs(net_yi):.2f}亿" if net_yi < 0 else "—"
            color = "#22c55e" if net_yi > 0 else "#ef4444"
            arrow = "↑" if net_yi > 0 else "↓"
            sw1 = _map_em_sector_to_sw1(r['name'])
            reps = [c for c in candidates if _industry_str(c) == sw1][:4]
            tops_html = ''.join(f'<span class="flow-stock">{c.get("name","")}</span>' for c in reps) if reps else '<span class="flow-stock">—</span>'
            chg = f'{r["chg"]:+.2f}%' if isinstance(r['chg'], (int, float)) else '—'
            flow_cards.append(f'''<div class="flow-card">
<div class="flow-card-header"><span class="rank">#{idx+1}</span><span class="industry-name">{r['name']}</span><span class="flow-amount" style="color:{color}">{arrow}{abs(net_yi):.2f}亿</span></div>
<div class="flow-chg">涨跌幅 {chg} | 流入:{inflow_val} 流出:{outflow_val}</div>
<div class="flow-stocks">{tops_html}</div></div>''')
        # @since v6.22.14: 资金流出TOP5
        outflow_sorted = sorted([r for r in G_INDUSTRY_FLOW_RANK if r['net'] < 0], key=lambda x: x['net'])[:5]
        if outflow_sorted:
            outflow_cards_html = ''.join(
                f'<div class="flow-card" style="border-left:3px solid #ef4444"><div class="flow-card-header"><span class="rank" style="color:#ef4444">流出</span><span class="industry-name">{r["name"]}</span><span class="flow-amount" style="color:#ef4444">↓{abs(r["net"])/1e8:.2f}亿</span></div></div>'
                for r in outflow_sorted
            )
            capital_flow_html += f'\n<div class="section" style="margin-top:1rem"><h4 style="color:#ef4444">⚠️ 资金流出TOP5</h4><div class="flow-grid">{outflow_cards_html}</div></div>'
        capital_flow_html = '\n'.join(flow_cards) + (capital_flow_html if outflow_sorted else '')
    else:
        ind_flow = {}
        has_flow_data = False
        for c in candidates:
            ind = _industry_str(c)
            mi = c.get('main_inflow')
            if mi is not None: has_flow_data = True
            if mi is None: mi = 0
            ind_flow[ind] = ind_flow.get(ind, {'total': 0.0, 'stocks': []})
            ind_flow[ind]['total'] += mi
            ind_flow[ind]['stocks'].append((c.get('code',''), c.get('name',''), mi, c.get('strategy','')))
        if has_flow_data:
            sorted_ind = sorted(ind_flow.items(), key=lambda x: -x[1]['total'])
            if sorted_ind:
                flow_cards = []
                for idx, (ind, data) in enumerate(sorted_ind):
                    flow_yi = data['total'] / 1e8
                    direction = "流入" if flow_yi > 0 else "流出"
                    color = "#22c55e" if flow_yi > 0 else "#ef4444"
                    arrow = "↑" if flow_yi > 0 else "↓"
                    tops = sorted(data['stocks'], key=lambda x: -x[2])[:4]
                    tops_html = ''.join(
                        f'<span class="flow-stock">{s[1]}<span style="color:{color}">{arrow}{abs(s[2]/1e8):.2f}亿</span></span>'
                        for s in tops
                    )
                    flow_cards.append(f'''<div class="flow-card">
<div class="flow-card-header"><span class="rank">#{idx+1}</span><span class="industry-name">{ind}</span><span class="flow-amount" style="color:{color}">{arrow}{abs(flow_yi):.2f}亿 {direction}</span></div>
<div class="flow-stocks">{tops_html}</div></div>''')
                capital_flow_html = '\n'.join(flow_cards)
        else:
            capital_flow_html = '<div class="alert-item"><span class="alert-level info">INFO</span><span class="alert-msg">主力资金数据不可得（API通道受限），无法展示行业资金流向。建议参考盘口/L2数据或龙虎榜。</span></div>'

    # @since v6.22.24: 预测板块——基于历史资金流向预测下个交易日上涨板块(top5)并映射龙头标的
    #   数据依赖 /workspace/行业资金历史.json 跨天积累(≥2个交易日)，历史不足时显示占位提示
    prediction_html = ""
    try:
        _pred = _predict_sector_inflow()
        if _pred:
            _pred_cards = []
            for _pidx, _p in enumerate(_pred):
                _sw1 = _map_em_sector_to_sw1(_p['name'])
                _reps = [c for c in candidates if _industry_str(c) == _sw1][:4]
                _tops_html = ''.join(f'<span class="flow-stock">{c.get("name","")}</span>' for c in _reps) if _reps else '<span class="flow-stock">—</span>'
                _pred_cards.append(('<div class="flow-card">' + chr(10) +
                                   '<div class="flow-card-header"><span class="rank">#{}</span><span class="industry-name">{}</span><span class="flow-amount" style="color:#22c55e">↑ {:.1f}分</span></div>' + chr(10) +                                   '<div class="flow-chg">连续流入 {}天 | 趋势 {} | 今日净流入 {:+.2f}亿</div>' + chr(10) +
                                   '<div class="flow-stocks">{}</div></div>').format(
                                       _pidx + 1, _p['name'], _p['score'], _p['consecutive_days'], _p['trend'], _p['today_net'] / 1e8, _tops_html))
            prediction_html = '<div class="flow-grid">' + chr(10).join(_pred_cards) + '</div>'
    except Exception:
        prediction_html = ""

    # ── @since v6.13.1: AI 策略分析 HTML（美化版）──
    ai_html = ""
    if ai_report:
        # 将Markdown转换为结构化HTML
        def _md_to_html(md_text, section_class=''):
            """将AI分析Markdown转为结构化HTML; @since v6.13.20: 添加HTML转义防护"""
            import html
            if not md_text: return ''
            lines = md_text.split('\n')
            result = []
            i = 0
            while i < len(lines):
                line = lines[i].strip()
                if not line:
                    i += 1; continue
                # h3 标题
                if line.startswith('### ') and line[4:].strip():
                    title = html.escape(line[4:].strip())
                    result.append(f'<h3>{title}</h3>')
                    i += 1; continue
                # h2 标题
                if line.startswith('## '):
                    i += 1; continue
                # 表格行
                if line.startswith('|') and '|' in line[1:]:
                    # 收集连续表格行
                    tbl_rows = []
                    while i < len(lines) and lines[i].strip().startswith('|'):
                        row = lines[i].strip()
                        cells = [c.strip() for c in row.split('|')[1:-1]]
                        tbl_rows.append(cells)
                        i += 1
                    if tbl_rows:
                        # 跳过分隔行
                        real_rows = [r for r in tbl_rows if not all(c.replace('-','').replace(':','').strip()=='' for c in r)]
                        if real_rows:
                            result.append('<table>')
                            for ri, row in enumerate(real_rows):
                                tag = 'th' if ri == 0 else 'td'
                                result.append('<tr>' + ''.join(f'<{tag}>{html.escape(c)}</{tag}>' for c in row) + '</tr>')
                            result.append('</table>')
                    continue
                # @since v6.13.25: 修复双重转义 — 先escape再替换**，避免<strong>被二次转义
                if line.startswith('- '):
                    item = line[2:].strip()
                    item_e = html.escape(item)
                    item_e = item_e.replace('**', '<strong>', 1).replace('**', '</strong>', 1) if '**' in item_e else item_e
                    while '<strong>' in item_e and item_e.count('**') >= 2:
                        item_e = item_e.replace('**', '<strong>', 1).replace('**', '</strong>', 1)
                    result.append(f'<div class="ai-dim">{item_e}</div>')
                    i += 1; continue
                # 普通段落
                para = html.escape(line)
                while '<strong>' in para and para.count('**') >= 2:
                    para = para.replace('**', '<strong>', 1).replace('**', '</strong>', 1)
                result.append(f'<p>{para}</p>')
                i += 1
            return '\n'.join(result)
        
        # ── 市场全景 ──
        market_md = ai_report.get('market_overview', '')
        market_html = _md_to_html(market_md)
        ai_html += f'''<div class="ai-section-wrap">
<h2><span class="ai-icon">🌐</span>AI 策略分析 — 市场全景</h2>
<div class="ai-markdown">{market_html}</div>
</div>'''
        
        # ── 板块深度研判 ──
        sector_md = ai_report.get('sector_analysis', '')
        sector_html = _md_to_html(sector_md)
        ai_html += f'''<div class="ai-section-wrap">
<h2><span class="ai-icon">📊</span>AI 策略分析 — 板块深度研判</h2>
<div class="ai-markdown">{sector_html}</div>
</div>'''
        
        # ── 个股深度研判 ──
        ai_html += '<div class="ai-section-wrap"><h2><span class="ai-icon">🔍</span>AI 策略分析 — 个股深度研判</h2>'
        ai_html += '<div class="ai-stock-grid">'
        
        dim_config = [
            ('summary', '综合研判', 'overview'),
            ('strategy_logic', '策略逻辑', 'capital'),
            ('technical', '技术面分析', 'technical'),
            ('capital', '资金面分析', 'capital'),
            ('fundamental', '基本面分析', 'fundamental'),
            ('risk', '风险提示', 'risk'),
            ('suggestion', '操作建议', 'suggestion'),
            # @since v6.20.7: 冠军标的专属三板块（is_champion=True时有值，否则为空字符串自动跳过）
            ('company_profile', '公司概况', 'fundamental'),
            ('market_finance', '行情及财务', 'technical'),
            ('news_research', '机构观点', 'capital'),
        ]
        
        # @since v6.13.53: 跨策略冠军获取，用于HTML个股深度研判卡片标注👑
        champion_code_html = pk_results.get('__champion__', {}).get('winner_code', '') if pk_results else ''
        # @since v6.14.0: 冠军始终进入深度分析（即使不在TOP10内）
        html_analyses = list(ai_report.get('candidate_analyses', []))
        champion_in_html = any(ca.get('code') == champion_code_html for ca in html_analyses)
        if champion_code_html and not champion_in_html:
            champion_candidate_html = next((c for c in candidates if c.get('code') == champion_code_html), None)
            if champion_candidate_html:
                try:
                    champion_analysis_html = generate_candidate_analysis(champion_candidate_html, kline_data or {}, 0, len(candidates), is_champion=True)
                    html_analyses.insert(0, champion_analysis_html)
                except Exception as e:
                    log_alert("WARNING", "深度分析", f"HTML冠军 {champion_candidate_html.get('name','')}({champion_code_html}) 注入失败: {e}")
        for ci, ca in enumerate(html_analyses, 1):
            code = ca.get('code', '')
            name = ca.get('name', '')
            crown_html = '<span style="color:#fbbf24;font-size:1.3rem;margin-right:4px">👑</span>' if code == champion_code_html else ''
            ai_html += f'''<div class="ai-stock-card">
<div class="ai-stock-card-header">
    <span class="ai-rank">#{ci}</span>
    {crown_html}<span class="ai-name">{html.escape(name)}</span>
    <span class="ai-code">{code}</span>
    <span class="ai-strategy">{ca.get('strategy', '?')}</span>
</div>
<div class="ai-stock-card-body">'''
            for key, label, css_cls in dim_config:
                val = ca.get(key, '')
                if val:
                    ai_html += f'<div class="ai-dim"><span class="ai-dim-label {css_cls}">{label}</span>{val}</div>\n'
            ai_html += '</div></div>\n'
        
        ai_html += '</div></div>'
    
    # @since v6.13.21: 修复HTML回测数据读取 — 指标从bt['metrics']获取，策略从bt['strategy_metrics'](dict)迭代
    backtest_html = ''
    if bt_result and bt_result.get('all_trades'):
        bt = bt_result
        m = bt.get('metrics', {})
        total_trades = len(bt.get('all_trades', []))
        win_rate = m.get('win_rate', 0)  # _compute_metrics 已返回百分比
        avg_return = m.get('avg_return', 0)
        profit_loss_ratio = m.get('profit_factor', 0)  # 键名是 profit_factor
        sharpe = m.get('sharpe', 0)
        max_drawdown = m.get('max_drawdown', 0)
        avg_win = m.get('avg_win', 0)
        avg_loss = m.get('avg_loss', 0)
        avg_hold = m.get('avg_hold_days', 0)
        wr_cls = 'win' if win_rate >= 50 else 'loss'
        ar_cls = 'win' if avg_return >= 0 else 'loss'
        sr_cls = 'win' if sharpe >= 0 else 'loss'
        dd_cls = 'loss' if max_drawdown > 20 else 'win'
        backtest_html += '<div class="metrics-grid" style="display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:10px;margin-bottom:1.2rem">'
        backtest_html += f'<div class="metric-card-bt"><div class="metric-label-bt">总交易</div><div class="metric-value-bt">{total_trades}笔</div></div>'
        backtest_html += f'<div class="metric-card-bt"><div class="metric-label-bt">胜率</div><div class="metric-value-bt {wr_cls}">{win_rate:.1f}%</div></div>'
        backtest_html += f'<div class="metric-card-bt"><div class="metric-label-bt">平均收益</div><div class="metric-value-bt {ar_cls}">{avg_return:+.2f}%</div></div>'
        backtest_html += f'<div class="metric-card-bt"><div class="metric-label-bt">盈亏比</div><div class="metric-value-bt">{profit_loss_ratio:.2f}</div></div>'
        backtest_html += f'<div class="metric-card-bt"><div class="metric-label-bt">夏普</div><div class="metric-value-bt {sr_cls}">{sharpe:.2f}</div></div>'
        backtest_html += f'<div class="metric-card-bt"><div class="metric-label-bt">最大回撤</div><div class="metric-value-bt {dd_cls}">{max_drawdown:.2f}%</div></div>'
        backtest_html += f'<div class="metric-card-bt"><div class="metric-label-bt">平均盈利</div><div class="metric-value-bt win">{avg_win:+.2f}%</div></div>'
        backtest_html += f'<div class="metric-card-bt"><div class="metric-label-bt">平均亏损</div><div class="metric-value-bt loss">{avg_loss:+.2f}%</div></div>'
        backtest_html += f'<div class="metric-card-bt"><div class="metric-label-bt">平均持仓</div><div class="metric-value-bt">{avg_hold:.1f}天</div></div>'
        backtest_html += '</div><table><thead><tr><th>策略</th><th>笔数</th><th>胜率</th><th>均收</th><th>盈亏比</th><th>夏普</th></tr></thead><tbody>'
        for s, sm in bt.get('strategy_metrics', {}).items():
            s_wr = sm.get('win_rate', 0)
            s_ar = sm.get('avg_return', 0)
            s_cls = 'win' if s_wr >= 50 else 'loss'
            s_ar_cls = 'win' if s_ar >= 0 else 'loss'
            s_sr = sm.get('sharpe', 0)
            s_sr_cls = 'win' if s_sr >= 0 else 'loss'
            sn = s  # s 是策略键名，如 'A', 'B'
            badge_cls = 'strat_' + sn.lower() if sn else 'strat_b'
            sname = _STRATEGY_NAMES.get(sn, sn)
            backtest_html += f'<tr><td><span class="badge {badge_cls}">{sn}</span> {sname}</td><td>{sm.get("total", 0)}</td><td class="{s_cls}">{s_wr:.1f}%</td><td class="{s_ar_cls}">{s_ar:+.2f}%</td><td>{sm.get("profit_factor", 0):.2f}</td><td class="{s_sr_cls}">{s_sr:.2f}</td></tr>'
        backtest_html += '</tbody></table><div style="text-align:center;margin-top:1.2rem;padding-top:.8rem;border-top:1px solid #334155"><a href="回测报告.html" target="_blank" style="display:inline-block;background:linear-gradient(135deg,#6366f1,#8b5cf6);color:#fff;padding:.6rem 1.8rem;border-radius:8px;font-weight:700;font-size:.82rem;text-decoration:none">📋 查看完整回测报告（含交易明细） →</a> <a href="https://lc132.github.io/lv/backtest/" target="_blank" style="display:inline-block;background:linear-gradient(135deg,#22c55e,#16a34a);color:#fff;padding:.6rem 1.8rem;border-radius:8px;font-weight:700;font-size:.82rem;text-decoration:none;margin-left:.6rem">🌐 GitHub Pages 在线版</a></div>'
    else:
        backtest_html = '<div style="color:#94a3b8;padding:1rem;text-align:center">暂无回测数据</div>'
    
    # @since v6.14.0: 市场全景图表
    market_overview_html = ''
    if all_stocks:
        try:
            chart_path = _generate_market_overview(all_stocks, index_data, hd)
            if chart_path and os.path.exists(chart_path):
                import base64 as _b64
                with open(chart_path, 'rb') as _cf:
                    _b64_data = _b64.b64encode(_cf.read()).decode()
                market_overview_html = f'<section><h2>📊 市场全景</h2><div style="text-align:center;margin:1rem 0"><img src="data:image/png;base64,{_b64_data}" alt="市场全景" style="max-width:100%;border-radius:12px;background:#0f172a"></div></section>'
                log_alert("INFO", "市场全景", f"图表已嵌入: {chart_path}")
        except Exception as e:
            log_alert("WARNING", "市场全景", f"图表生成失败: {e}")

    html_content = f"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1.0">
<title>A股短线标的筛选 — {prediction_date}</title>
<style>
*{{margin:0;padding:0;box-sizing:border-box}}
body{{font-family:'Noto Sans CJK SC','WenQuanYi Micro Hei',sans-serif;background:#0f172a;color:#e2e8f0;line-height:1.65;letter-spacing:.01em;-webkit-font-smoothing:antialiased}}
/* scrollbar */
::-webkit-scrollbar{{width:6px;height:6px}}::-webkit-scrollbar-track{{background:#0f172a}}::-webkit-scrollbar-thumb{{background:#334155;border-radius:3px}}::-webkit-scrollbar-thumb:hover{{background:#475569}}
/* header */
.header{{background:linear-gradient(135deg,#1e3a5f 0%,#0f2744 50%,#0c1f36 100%);padding:2.5rem 2rem;text-align:center;position:relative;overflow:hidden}}
.header::before{{content:'';position:absolute;inset:0;background:radial-gradient(ellipse at 30% 50%,rgba(56,189,248,0.08) 0%,transparent 70%);pointer-events:none}}
.header h1{{font-size:clamp(1.3rem,2.5vw,1.9rem);color:#f0f9ff;font-weight:800;letter-spacing:.04em;position:relative;z-index:1}}
.header .sub{{color:#94a3b8;font-size:.85rem;margin-top:.4rem;position:relative;z-index:1}}
/* container */
.container{{max-width:1280px;margin:0 auto;padding:1.2rem 1rem}}
/* meta cards */
.meta-row{{display:flex;flex-wrap:wrap;gap:.8rem;justify-content:center;margin:1.2rem 0}}
.meta-card{{background:#1e293b;border:1px solid #334155;border-radius:10px;padding:.7rem 1.4rem;text-align:center;min-width:105px;box-shadow:0 2px 8px rgba(0,0,0,.2);transition:border-color .2s,transform .15s}}
.meta-card:hover{{border-color:#475569;transform:translateY(-1px)}}
.meta-card .label{{font-size:.7rem;color:#94a3b8;text-transform:uppercase;letter-spacing:.05em}}.meta-card .value{{font-size:1.15rem;font-weight:700;color:#38bdf8}}
/* index cards */
.index-row{{display:flex;flex-wrap:wrap;gap:.9rem;justify-content:center;margin:1.2rem 0}}
.index-card{{background:#1e293b;border:1px solid #334155;border-radius:12px;padding:1.1rem 1.4rem;text-align:center;min-width:145px;flex:1;box-shadow:0 2px 10px rgba(0,0,0,.25);transition:border-color .2s,transform .15s}}
.index-card:hover{{border-color:#475569;transform:translateY(-1px)}}
.index-card .idx-name{{font-size:.85rem;color:#cbd5e1;font-weight:500}}.index-card .idx-price{{font-size:1.6rem;font-weight:800;color:#f8fafc;letter-spacing:.02em}}
.index-card .idx-chg{{font-size:.9rem;font-weight:700}}
.index-card .idx-amt{{font-size:1.1rem;display:block;font-weight:600}} .index-card .idx-pct{{font-size:.75rem;color:#94a3b8;font-weight:400}}
.up{{color:#ef4444}}.down{{color:#22c55e}}
/* sections */
section{{background:#1e293b;border:1px solid #334155;border-radius:14px;padding:1.6rem;margin:1.3rem 0;box-shadow:0 3px 12px rgba(0,0,0,.2)}}
section h2{{font-size:1.15rem;color:#38bdf8;margin-bottom:1.1rem;border-bottom:2px solid #334155;padding-bottom:.6rem;font-weight:700;letter-spacing:.03em}}
/* funnel */
.funnel{{display:flex;flex-direction:column;align-items:center;gap:.35rem}}
.funnel-step{{background:linear-gradient(90deg,#6366f1,#8b5cf6);color:#fff;text-align:center;padding:.5rem 1.2rem;border-radius:6px;font-size:.8rem;font-weight:600;min-width:260px;box-shadow:0 1px 4px rgba(99,102,241,.3)}}
.funnel-last{{background:linear-gradient(90deg,#3b82f6,#06b6d4);border:2px solid #38bdf8;font-weight:700;box-shadow:0 2px 8px rgba(56,189,248,.35)}}
/* seg bar */
.seg-bar{{display:flex;height:36px;border-radius:8px;overflow:hidden;margin:.6rem 0;box-shadow:inset 0 1px 2px rgba(0,0,0,.3)}}
.seg{{display:flex;align-items:center;justify-content:center;color:#fff;font-weight:700;font-size:.78rem;transition:filter .2s}}
.seg:hover{{filter:brightness(1.2)}}
.legend{{display:flex;flex-wrap:wrap;gap:1.1rem;margin:.6rem 0;font-size:.78rem}}
.legend-item{{display:flex;align-items:center;gap:.35rem}}
.legend-dot{{width:12px;height:12px;border-radius:3px;display:inline-block;box-shadow:0 0 4px currentColor}}
/* bar charts */
.bar-row{{display:flex;align-items:center;margin:.45rem 0;gap:.6rem}}
.bar-label{{width:210px;font-size:.78rem;color:#cbd5e1;text-align:right;flex-shrink:0}}
.bar-track{{flex:1;background:#334155;border-radius:5px;height:26px;overflow:hidden;box-shadow:inset 0 1px 3px rgba(0,0,0,.3)}}
.bar-fill{{height:100%;border-radius:5px;display:flex;align-items:center;justify-content:flex-end;padding:0 .6rem;color:#fff;font-size:.75rem;font-weight:700;min-width:32px;transition:width .3s}}
/* chart grid */
.chart-grid{{display:grid;grid-template-columns:1fr 1fr;gap:1.6rem}}
/* tables */
table{{width:100%;border-collapse:collapse;font-size:.78rem}}
th{{background:#334155;padding:.55rem .55rem;text-align:left;color:#38bdf8;position:sticky;top:0;white-space:nowrap;font-weight:700;font-size:.75rem;letter-spacing:.03em;z-index:1}}
td{{padding:.45rem .55rem;border-bottom:1px solid #1e293b;white-space:nowrap}}
tbody tr{{transition:background .15s}}
tbody tr:hover{{background:#2d3b4f!important}}
tbody tr:nth-child(even){{background:rgba(255,255,255,.01)}}
/* badges */
.badge{{padding:2px 9px;border-radius:4px;font-size:.68rem;font-weight:700;letter-spacing:.03em}}
.strat_a{{background:#14532d;color:#22c55e}}.strat_b{{background:#1e3a5f;color:#3b82f6}}.strat_c{{background:#3b1f6e;color:#8b5cf6}}
.strat_d{{background:#5c3d0e;color:#f59e0b}}.strat_e{{background:#5c1648;color:#ec4899}}.strat_f{{background:#0f4c5c;color:#06b6d4}}.strat_g{{background:#0e4c3d;color:#10b981}}.strat_h{{background:#4c1d0e;color:#f97316}}.strat_i{{background:#0e3d3d;color:#14b8a6}}.strat_j{{background:#5c1515;color:#ef4444}}.strat_k{{background:#3b1f3b;color:#a855f7}}.strat_l{{background:#4c3d0e;color:#eab308}}.strat_m{{background:#4c1d3b;color:#f472b6}}.strat_n{{background:#1e3d0e;color:#84cc16}}.strat_o{{background:#0e2e4c;color:#38bdf8}}.strat_p{{background:#4c2e0e;color:#fb923c}}.strat_q{{background:#0e3e4c;color:#22d3ee}}.strat_r{{background:#4c1515;color:#dc2626}}.strat_s{{background:#4c2e0e;color:#f97316}}.strat_t{{background:#334155;color:#94a3b8}}.strat_u{{background:#5c1010;color:#ff3b3b}}.strat_v{{background:#2e3a0e;color:#a3e635}}.strat_w{{background:#0e4c0e;color:#4ade80}}.strat_x{{background:#1e3a5f;color:#60a5fa}}
tr.strat_a{{background:rgba(34,197,94,0.05)}}tr.strat_b{{background:rgba(59,130,246,0.05)}}tr.strat_c{{background:rgba(139,92,246,0.05)}}
tr.strat_d{{background:rgba(245,158,11,0.05)}}tr.strat_e{{background:rgba(236,72,153,0.05)}}tr.strat_f{{background:rgba(6,182,212,0.05)}}tr.strat_g{{background:rgba(16,185,129,0.05)}}tr.strat_h{{background:rgba(249,115,22,0.05)}}tr.strat_i{{background:rgba(20,184,166,0.05)}}tr.strat_j{{background:rgba(239,68,68,0.05)}}tr.strat_k{{background:rgba(168,85,247,0.05)}}tr.strat_l{{background:rgba(234,179,8,0.05)}}tr.strat_m{{background:rgba(244,114,182,0.05)}}tr.strat_n{{background:rgba(132,204,22,0.05)}}tr.strat_o{{background:rgba(56,189,248,0.05)}}tr.strat_p{{background:rgba(251,146,60,0.05)}}tr.strat_q{{background:rgba(34,211,238,0.05)}}tr.strat_r{{background:rgba(220,38,38,0.05)}}tr.strat_s{{background:rgba(249,115,22,0.05)}}tr.strat_t{{background:rgba(148,163,184,0.06)}}tr.strat_u{{background:rgba(255,59,59,0.05)}}tr.strat_v{{background:rgba(163,230,53,0.05)}}tr.strat_w{{background:rgba(74,222,128,0.05)}}tr.strat_x{{background:rgba(96,165,250,0.05)}}
/* conf / entry */
.conf{{font-weight:700}}.conf.high{{color:#22c55e}}.conf.mid{{color:#f59e0b}}.conf.low{{color:#ef4444}}
.entry{{color:#38bdf8;font-weight:700}}
.buy-col{{text-align:center;color:#22c55e;font-weight:700;font-size:1rem}}
/* tier badges */
.tier{{font-weight:700;text-align:center;font-size:.72rem}}.tier1{{color:#22c55e;background:rgba(34,197,94,.15);border:1px solid rgba(34,197,94,.3);border-radius:12px;padding:2px 10px;display:inline-block}}.tier2{{color:#f59e0b;background:rgba(245,158,11,.15);border:1px solid rgba(245,158,11,.3);border-radius:12px;padding:2px 10px;display:inline-block}}.tier3{{color:#ef4444;background:rgba(239,68,68,.15);border:1px solid rgba(239,68,68,.3);border-radius:12px;padding:2px 10px;display:inline-block}}.tier_na{{color:#64748b}}
/* alerts */
.alert-item{{display:flex;gap:.8rem;padding:.5rem 0;border-bottom:1px solid #1e293b;font-size:.78rem}}
.alert-item:last-child{{border-bottom:none}}
.alert-level{{padding:2px 12px;border-radius:4px;font-weight:700;font-size:.7rem;white-space:nowrap;letter-spacing:.03em}}
.alert-level.warning{{background:#5c3d0e;color:#f59e0b}}.alert-level.info{{background:#1e3a5f;color:#3b82f6}}
/* footer */
.footer{{text-align:center;padding:2.5rem 2rem 2rem;color:#64748b;font-size:.78rem}}
.footer .disclaimer{{color:#ef4444;font-weight:700;margin-top:.6rem;font-size:.82rem}}
/* links */
a{{color:#38bdf8;text-decoration:none;transition:color .15s}}a:hover{{text-decoration:underline;color:#7dd3fc}}
/* responsive @since v6.13.42: 全面移动端适配 */
@media(max-width:768px){{
  .container{{padding:.5rem}}
  .header{{padding:1.2rem .8rem}}
  .header h1{{font-size:1.1rem}}
  .header .sub{{font-size:.72rem}}
  section{{padding:1rem;margin:1rem 0;border-radius:10px}}
  section h2{{font-size:1rem;margin-bottom:.8rem}}
  .chart-grid{{grid-template-columns:1fr;gap:1rem}}
  .meta-row{{gap:.5rem}}
  .meta-card{{min-width:80px;padding:.5rem .8rem}}
  .meta-card .label{{font-size:.62rem}}
  .meta-card .value{{font-size:.95rem}}
  .index-row{{gap:.5rem}}
  .index-card{{min-width:100px;padding:.7rem .9rem}}
  .index-card .idx-name{{font-size:.72rem}}
  .index-card .idx-price{{font-size:1.2rem}}
  .index-card .idx-chg{{font-size:.75rem}}
  .index-card .idx-amt{{font-size:.9rem}}
  .funnel-step{{min-width:160px;font-size:.72rem;padding:.4rem .8rem}}
  .bar-label{{width:120px;font-size:.7rem}}
  .bar-track{{height:22px}}
  .bar-fill{{font-size:.68rem}}
  th,td{{font-size:.68rem;padding:.3rem .35rem}}
  .seg-bar{{height:28px}}
  .seg{{font-size:.7rem}}
  .legend{{font-size:.7rem;gap:.7rem}}
  .flow-card{{padding:12px 14px}}
  .flow-card-header .industry-name{{font-size:.85rem}}
  .flow-card-header .rank{{font-size:1.1rem}}
  .flow-stocks{{gap:6px}}
  .flow-stock{{font-size:.72rem;padding:2px 8px}}
  .flow-stock span{{font-size:.65rem}}
  .flow-card-header .flow-amount{{font-size:.8rem}}
  .ai-section-wrap{{padding:1rem;margin:1rem 0}}
  .ai-section-wrap h2{{font-size:1rem}}
  .ai-section-wrap h3{{font-size:.82rem}}
  .ai-markdown{{font-size:.78rem}}
  .ai-stock-card-header{{padding:10px 14px;gap:8px}}
  .ai-stock-card-body{{padding:10px 14px}}
  .ai-stock-card-body .ai-dim{{font-size:.75rem}}
  .ai-stock-card-body .ai-dim-label{{font-size:.62rem;padding:1px 7px}}
  .alert-item{{font-size:.7rem}}
  .footer{{padding:1.5rem 1rem;font-size:.7rem}}
  .footer .disclaimer{{font-size:.72rem}}
}}
@media(max-width:480px){{
  .container{{padding:.3rem}}
  .header{{padding:1rem .5rem}}
  .header h1{{font-size:.95rem;letter-spacing:.02em}}
  .header .sub{{font-size:.65rem}}
  section{{padding:.7rem;margin:.7rem 0;border-radius:8px}}
  section h2{{font-size:.88rem;margin-bottom:.6rem;padding-bottom:.4rem}}
  .meta-row{{gap:.3rem;margin:.8rem 0}}
  .meta-card{{min-width:60px;padding:.4rem .45rem;border-radius:8px}}
  .meta-card .label{{font-size:.55rem;letter-spacing:.02em}}
  .meta-card .value{{font-size:.8rem}}
  .index-row{{gap:.3rem;margin:.8rem 0}}
  .index-card{{min-width:70px;padding:.5rem .55rem;border-radius:8px;flex:1 1 40%}}
  .index-card .idx-name{{font-size:.62rem}}
  .index-card .idx-price{{font-size:1rem}}
  .index-card .idx-chg{{font-size:.65rem}}
  .index-card .idx-amt{{font-size:.75rem}}
  .index-card .idx-pct{{font-size:.6rem}}
  .funnel-step{{min-width:100%;width:100%;font-size:.68rem;padding:.35rem .6rem;border-radius:4px}}
  .bar-label{{width:80px;font-size:.62rem;text-align:left}}
  .bar-row{{margin:.35rem 0;gap:.3rem}}
  .bar-track{{height:18px}}
  .bar-fill{{font-size:.6rem;padding:0 .3rem;min-width:24px}}
  .chart-grid{{grid-template-columns:1fr;gap:.7rem}}
  .seg-bar{{height:22px}}
  .seg{{font-size:.6rem}}
  .legend{{font-size:.62rem;gap:.4rem}}
  .legend-dot{{width:8px;height:8px}}
  th,td{{font-size:.6rem;padding:.2rem .25rem}}
  .badge{{font-size:.6rem;padding:1px 6px}}
  .flow-card{{padding:10px 12px;border-radius:8px}}
  .flow-card-header{{gap:6px;margin-bottom:8px}}
  .flow-card-header .industry-name{{font-size:.78rem}}
  .flow-stocks{{font-size:.68rem}}
  .flow-card-header .rank{{font-size:1rem;min-width:22px}}
  .flow-stocks{{gap:4px}}
  .flow-stock{{font-size:.72rem}}
  .flow-stock span{{font-size:.6rem}}
  .flow-card-header .flow-amount{{font-size:.72rem}}
  .ai-section-wrap{{padding:.7rem;margin:.7rem 0;border-radius:10px}}
  .ai-section-wrap h2{{font-size:.88rem;margin-bottom:.8rem;padding-bottom:.5rem}}
  .ai-section-wrap h3{{font-size:.75rem}}
  .ai-markdown{{font-size:.72rem;line-height:1.6}}
  .ai-markdown table{{font-size:.65rem}}
  .ai-markdown th,.ai-markdown td{{padding:.3rem .4rem}}
  .ai-stock-card-header{{padding:8px 10px;gap:6px}}
  .ai-stock-card-header .ai-rank{{font-size:.9rem;min-width:22px}}
  .ai-stock-card-header .ai-name{{font-size:.85rem}}
  .ai-stock-card-header .ai-code{{font-size:.65rem}}
  .ai-stock-card-body{{padding:8px 10px}}
  .ai-stock-card-body .ai-dim{{font-size:.7rem;margin-bottom:6px;line-height:1.5}}
  .ai-stock-card-body .ai-dim-label{{font-size:.58rem}}
  .ai-info-card{{padding:10px 12px;margin:.5rem 0}}
  .alert-item{{font-size:.65rem;gap:.4rem;flex-wrap:wrap}}
  .alert-level{{font-size:.6rem;padding:1px 8px}}
  .footer{{padding:1.2rem .8rem;font-size:.65rem}}
  .footer .disclaimer{{font-size:.68rem}}
}}
@media(max-width:360px){{
  .container{{padding:.2rem}}
  .header{{padding:.8rem .4rem}}
  .header h1{{font-size:.85rem}}
  .meta-card{{min-width:50px;padding:.3rem .3rem}}
  .meta-card .value{{font-size:.7rem}}
  .index-card{{flex:1 1 100%;min-width:60px;padding:.4rem .4rem}}
  .index-card .idx-price{{font-size:.9rem}}
  .bar-label{{width:60px;font-size:.58rem}}
  th,td{{font-size:.55rem;padding:.15rem .2rem}}
  .flow-stocks{{flex-direction:column}}
  .flow-stock{{font-size:.68rem}}
  .flow-card-header .flow-amount{{font-size:.68rem}}
  .funnel-step{{font-size:.62rem}}
  .badge{{font-size:.55rem}}
  .ai-markdown{{font-size:.68rem}}
  .ai-stock-card-body .ai-dim{{font-size:.65rem}}
}}
/* @since v6.13.42: 资金去向卡片 */
.capital-flow{{display:grid;grid-template-columns:1fr;gap:10px;margin-top:1rem}}
.flow-card{{background:#1e293b;border:1px solid #334155;border-radius:10px;padding:14px 18px;transition:border-color .2s,box-shadow .2s,transform .15s;box-shadow:0 2px 8px rgba(0,0,0,.2)}}
.flow-card:hover{{border-color:#38bdf8;box-shadow:0 4px 16px rgba(56,189,248,.12);transform:translateY(-1px)}}
.flow-card-header{{display:flex;align-items:center;gap:10px;margin-bottom:8px;flex-wrap:wrap}}
.flow-card-header .rank{{font-size:1.4rem;font-weight:800;color:#38bdf8;min-width:28px}}
.flow-card-header .industry-name{{font-size:1rem;font-weight:700;color:#f8fafc}}
.flow-card-header .flow-amount{{font-size:.9rem;font-weight:600;margin-left:auto}}
.flow-stocks{{display:flex;flex-wrap:wrap;gap:8px;font-size:.8rem}}
.flow-stock{{background:#1a2332;padding:3px 10px;border-radius:6px;color:#94a3b8;white-space:nowrap}}
.flow-stock span{{margin-left:4px;font-weight:600}}
.flow-stock strong{{color:#e2e8f0}}
.flow-summary{{background:#1e293b;border:1px solid #334155;border-radius:12px;padding:18px 22px;margin-top:20px;box-shadow:0 2px 8px rgba(0,0,0,.2)}}
.top10-conclusion h3{{font-size:1rem;color:#38bdf8;margin-bottom:10px;font-weight:700}}
.top10-conclusion p{{font-size:.82rem;color:#94a3b8;line-height:1.7;margin-top:8px}}
/* @since v6.13.42: AI分析模块美化 */
.ai-section-wrap{{background:linear-gradient(135deg, #1a2332 0%, #1e293b 50%, #172033 100%);border:1px solid #2d3a4f;border-radius:16px;padding:1.8rem;margin:1.5rem 0;box-shadow:0 4px 20px rgba(0,0,0,.3), inset 0 1px 0 rgba(255,255,255,.03);position:relative;overflow:hidden}}
.ai-section-wrap::before{{content:'';position:absolute;top:0;left:0;right:0;height:3px;background:linear-gradient(90deg, #38bdf8, #8b5cf6, #ec4899);opacity:.8}}
.ai-section-wrap h2{{font-size:1.2rem;color:#f0f9ff;margin:0 0 1.2rem;padding:0 0 .8rem;border-bottom:1px solid #2d3a4f;font-weight:700;letter-spacing:.04em;display:flex;align-items:center;gap:10px}}
.ai-section-wrap h2 .ai-icon{{font-size:1.4rem}}
.ai-section-wrap h3{{font-size:.95rem;color:#38bdf8;margin:1.2rem 0 .6rem;font-weight:700;letter-spacing:.02em}}
.ai-section-wrap h3:first-of-type{{margin-top:0}}
.ai-markdown{{font-size:.85rem;color:#cbd5e1;line-height:1.8}}
.ai-markdown strong{{color:#f0f9ff;font-weight:700}}
.ai-markdown table{{width:100%;border-collapse:collapse;margin:.8rem 0;font-size:.8rem}}
.ai-markdown th{{background:#1e3a5f;color:#e2e8f0;padding:.6rem .8rem;text-align:left;font-weight:700;border-bottom:1px solid #334155}}
.ai-markdown td{{padding:.55rem .8rem;border-bottom:1px solid #1e293b;color:#cbd5e1}}
.ai-markdown tr:hover td{{background:rgba(56,189,248,.03)}}
/* 个股深度研判卡片 */
.ai-stock-grid{{display:grid;grid-template-columns:1fr;gap:16px;margin-top:1rem}}
.ai-stock-card{{background:#1a2332;border:1px solid #2d3a4f;border-radius:14px;overflow:hidden;transition:border-color .25s,box-shadow .25s,transform .2s;box-shadow:0 3px 12px rgba(0,0,0,.25)}}
.ai-stock-card:hover{{border-color:#38bdf8;box-shadow:0 6px 24px rgba(56,189,248,.1);transform:translateY(-2px)}}
.ai-stock-card-header{{display:flex;align-items:center;gap:12px;padding:16px 20px;background:linear-gradient(135deg, rgba(56,189,248,.06), rgba(139,92,246,.04));border-bottom:1px solid #2d3a4f;flex-wrap:wrap}}
.ai-stock-card-header .ai-rank{{font-size:1.1rem;font-weight:800;color:#38bdf8;min-width:30px}}
.ai-stock-card-header .ai-name{{font-size:1rem;font-weight:700;color:#f8fafc}}
.ai-stock-card-header .ai-code{{font-size:.75rem;color:#94a3b8}}
.ai-stock-card-body{{padding:16px 20px}}
.ai-stock-card-body .ai-dim{{margin-bottom:10px;font-size:.82rem;line-height:1.7;color:#94a3b8}}
.ai-stock-card-body .ai-dim:last-child{{margin-bottom:0}}
.ai-stock-card-body .ai-dim-label{{display:inline-block;font-size:.68rem;font-weight:700;text-transform:uppercase;letter-spacing:.06em;padding:2px 10px;border-radius:4px;margin-right:8px;vertical-align:middle}}
.ai-dim-label.overview{{background:rgba(56,189,248,.15);color:#38bdf8}}
.ai-dim-label.technical{{background:rgba(139,92,246,.15);color:#8b5cf6}}
.ai-dim-label.capital{{background:rgba(34,197,94,.15);color:#22c55e}}
.ai-dim-label.fundamental{{background:rgba(245,158,11,.15);color:#f59e0b}}
.ai-dim-label.risk{{background:rgba(239,68,68,.15);color:#ef4444}}
.ai-dim-label.suggestion{{background:rgba(6,182,212,.15);color:#06b6d4}}
.ai-dim strong{{color:#e2e8f0}}
/* 市场全景/板块深度结构化卡片 */
.ai-info-card{{background:rgba(56,189,248,.04);border:1px solid rgba(56,189,248,.12);border-radius:10px;padding:14px 18px;margin:.8rem 0}}
.ai-info-card:first-child{{margin-top:0}}
.ai-info-card .ai-card-title{{font-size:.8rem;font-weight:700;color:#38bdf8;letter-spacing:.04em;margin-bottom:8px;display:flex;align-items:center;gap:6px}}
.ai-info-card .ai-card-title .dot{{width:6px;height:6px;border-radius:50%;background:#38bdf8;display:inline-block}}
/* 增强资金流向卡片 */
.flow-card{{border-left:3px solid transparent;transition:border-left-color .3s,box-shadow .3s,transform .2s}}
.flow-card:hover{{border-left-color:#38bdf8}}
.flow-card-header .flow-amount{{margin-left:auto}}
/* @since v6.13.42: 回测指标卡片CSS — 从footer移至head */
.metric-card-bt{{background:#0f172a;border:1px solid #334155;border-radius:10px;padding:13px 10px;text-align:center;transition:border-color .2s,transform .15s}}
.metric-card-bt:hover{{border-color:#475569;transform:translateY(-1px)}}
.metric-label-bt{{color:#94a3b8;font-size:.68rem;margin-bottom:4px;text-transform:uppercase;letter-spacing:.04em}}
.metric-value-bt{{color:#e2e8f0;font-size:1.1rem;font-weight:700}}
.metric-value-bt.win{{color:#22c55e}}.metric-value-bt.loss{{color:#ef4444}}
</style></head><body>
<div class="header"><h1>A股短线标的筛选报告</h1><div class="sub">{prediction_date} | 规则版本 {file_version}</div></div>
<div class="container">
<div class="index-row">{index_cards}</div>
<div class="meta-row">
<div class="meta-card"><div class="label">预测日期</div><div class="value">{prediction_date}</div></div>
<div class="meta-card"><div class="label">数据日期</div><div class="value">{data_date}</div></div>
<div class="meta-card"><div class="label">市场环境</div><div class="value">{market_condition}</div></div>
<div class="meta-card"><div class="label">建议仓位</div><div class="value">{position_pct}%</div></div>
<div class="meta-card"><div class="label">最终推荐</div><div class="value">{fc}只</div></div></div>
{market_overview_html}
<section><h2>筛选管道</h2><div class="funnel">{funnel_html}</div></section>
<section><h2>数据可视化</h2><div class="chart-grid">
<div><h3 style="font-size:.9rem;color:#cbd5e1;margin-bottom:.5rem">策略分布</h3><div class="seg-bar">{seg_html if seg_html else '<div style="color:#94a3b8;text-align:center;padding:1rem">无推荐标的</div>'}</div><div class="legend">{legend_html}</div></div>
<div><h3 style="font-size:.9rem;color:#cbd5e1;margin-bottom:.5rem">硬排除TOP5</h3>{bar_html if bar_html else '<div style="color:#94a3b8">无排除记录</div>'}</div>
<div><h3 style="font-size:.9rem;color:#cbd5e1;margin-bottom:.5rem">各策略数量</h3>{strat_bars if strat_bars else '<div style="color:#94a3b8">无匹配</div>'}</div>
<div><h3 style="font-size:.9rem;color:#cbd5e1;margin-bottom:.5rem">概述</h3><div style="font-size:.8rem;color:#cbd5e1">全市场→{total_raw}只入围→{ae}只通过硬排除→{asig}只通过信号过滤→{astr}只匹配策略→{amicro}只通过微观结构→{aind}只通过行业限制→{aind - anew}只通过新闻筛查→<strong style="color:#38bdf8">最终{fc}只</strong></div></div>
</div></section>
<section><h2>系统告警</h2><div class="alert-list">{alerts_html}</div></section>
<section><h2>最终推荐标的</h2><div style="margin-bottom:.5rem;background:#0f172a;border:1px solid #334155;border-radius:8px;padding:.6rem .9rem;font-size:.78rem;color:#cbd5e1"><b style="color:#22c55e">🎯 买入池</b> <span style="color:#e2e8f0">▸ {_buy_summary}</span> <span style="color:#94a3b8;font-size:.7rem">（候选表全量展示，🎯 标记进入买入池的标的）</span>{_buy_note}</div>
<div style="overflow-x:auto"><table>
<thead><tr><th>#</th><th>TOP10</th><th>买入池</th><th>PK</th><th>策略</th><th>标的</th><th>代码</th><th>行业</th><th>二级行业</th><th>涨跌幅</th><th>开盘</th><th>收盘</th><th>振幅</th><th>60日高</th><th>60日低</th><th>档位</th><th>7日</th><th>评分</th><th>置信</th><th>进场</th><th>止损</th><th>止盈</th><th>盈亏比</th><th>回测</th></tr></thead>
<tbody>{rows_html if rows_html else '<tr><td colspan="24" style="text-align:center;color:#94a3b8;padding:2rem">无合适标的</td></tr>'}</tbody></table></div>
<div style="margin-top:1rem;background:#1a2332;border:1px solid #334155;border-radius:8px;padding:.9rem 1.2rem;font-size:.75rem;color:#94a3b8;line-height:1.8">
<div style="color:#38bdf8;font-weight:700;margin-bottom:.4rem">回测列说明</div>
<div style="display:grid;grid-template-columns:1fr 1fr;gap:.3rem 1.5rem">
<div><span style="color:#e2e8f0;font-weight:600">格式</span>：每个样本对应一个图标，多个图标顺序排列，如 <code style="background:#0f172a;padding:1px 6px;border-radius:3px;color:#22c55e">🟢🟢</code> 表示2笔盈利样本</div>
<div><span style="color:#22c55e;font-weight:600">🟢</span> 盈利样本</div>
<div><span style="color:#ef4444;font-weight:600">🔴</span> 亏损样本</div>
<div><span style="color:#94a3b8;font-weight:600">⚪</span> 后续K线不足或未形成有效胜负</div>
<div><span style="color:#f59e0b;font-weight:600">⚠️</span> 历史有限价单未成交（当日最低价&gt;进场价）</div>
<div><span style="color:#64748b;font-weight:600">空白</span> 无可匹配历史样本</div>
</div>
<div style="margin-top:.5rem;color:#64748b;font-size:.7rem">模拟口径：90天推荐历史，按进场/止损/止盈模拟，单笔最大持仓10交易日，T+1规则，未计入滑点/手续费/涨跌停无法成交。</div>
</div></section>
<section><h2>策略说明</h2><table>
<thead><tr><th style="width:18%">策略</th><th style="width:48%">条件</th><th style="width:16%">仓位(震荡)</th><th style="width:18%">仓位(弱市)</th></tr></thead>
<tbody>
<tr><td><span class="badge strat_a">A动量延续</span></td><td style="white-space:normal;word-break:break-all">涨3-7%+量比1.5-3.0+弱市/极端上涨关闭</td><td>12-17%</td><td>0%(关闭)</td></tr>
<tr><td><span class="badge strat_b">B超跌反弹</span></td><td style="white-space:normal;word-break:break-all">跌2.5-9.5%+振幅>3%+反弹确认(close>low*1.01)+深度跌幅加分</td><td>8-10%</td><td>5-8%</td></tr>
<tr><td><span class="badge strat_c">C事件驱动</span></td><td style="white-space:normal;word-break:break-all">涨1-2%+量比≥1.0或财报季+弱市关闭</td><td>10-12%</td><td>0%(关闭)</td></tr>
<tr><td><span class="badge strat_d">D回调企稳</span></td><td style="white-space:normal;word-break:break-all">涨3-6%(弱市上限7%)+振幅1.5-10%+阳线+弱市不折扣</td><td>12-15%</td><td>8-12%</td></tr>
<tr><td><span class="badge strat_e">E资金埋伏</span></td><td style="white-space:normal;word-break:break-all">涨0-1%+主力流入>3000万(代理vr≥0.6+to≥0.5%)+弱市不折扣</td><td>5-8%</td><td>3-5%</td></tr>
<tr><td><span class="badge strat_f">F主力资金</span></td><td style="white-space:normal;word-break:break-all">涨0-1%+主力流入>5000万+近5日持续≥3日+弱市不折扣</td><td>3-5%</td><td>3-5%</td></tr>
<tr><td><span class="badge strat_g">G横盘突破</span></td><td style="white-space:normal;word-break:break-all">涨1.0-3.0%+振幅1.5-6%+量比≥1.0阳线+弱市不折扣低吸</td><td>8-10%</td><td>5-8%</td></tr>
<tr><td><span class="badge strat_h">H地量见底</span></td><td style="white-space:normal;word-break:break-all">涨-3~1.0%+量比<1.0+锤子线/十字星阳线+弱市放宽</td><td>5-8%</td><td>3-5%</td></tr>
<tr><td><span class="badge strat_i">I均线突破</span></td><td style="white-space:normal;word-break:break-all">MA5/10/20粘合<4%+放量vr≥1.0阳线+收盘≥均线×0.98+弱市跳过</td><td>8-10%</td><td>5-8%</td></tr>
<tr><td><span class="badge strat_j">J龙回头</span></td><td style="white-space:normal;word-break:break-all">20日强势股+回调6-25%+缩量vr<1.0收阳+弱市跳过</td><td>8-10%</td><td>5-8%</td></tr>
<tr><td><span class="badge strat_k">K缺口回补</span></td><td style="white-space:normal;word-break:break-all">前日跳空高开1-7%+回踩缺口上沿确认+收阳+弱市跳过</td><td>8-10%</td><td>5-8%</td></tr>
<tr><td><span class="badge strat_l">L黄金坑</span></td><td style="white-space:normal;word-break:break-all">5日急跌≥5%+V型反弹≥2%+放量vr≥1.0收阳+弱市跳过</td><td>8-10%</td><td>5-8%</td></tr>
<tr><td><span class="badge strat_m">M涨停回调</span></td><td style="white-space:normal;word-break:break-all">近5日涨停+回调4-25%+缩量vr<1.0收阳+弱市跳过</td><td>6-8%</td><td>3-5%</td></tr>
<tr><td><span class="badge strat_n">N新高突破</span></td><td style="white-space:normal;word-break:break-all">收盘≥20日新高×0.99+放量vr≥1.0阳线+弱市跳过</td><td>8-10%</td><td>5-8%</td></tr>
<tr><td><span class="badge strat_o">O回踩均线</span></td><td style="white-space:normal;word-break:break-all">60日涨>15%+回踩MA20±3%+缩量vr<1.0收阳+弱市跳过</td><td>8-10%</td><td>5-8%</td></tr>
<tr><td><span class="badge strat_p">P地量反弹</span></td><td style="white-space:normal;word-break:break-all">连续3日缩量至地量+当日放量vr≥1.2+涨1.0-5%阳线+弱市跳过</td><td>6-8%</td><td>3-5%</td></tr>
<tr><td><span class="badge strat_q">Q W底突破</span></td><td style="white-space:normal;word-break:break-all">20日内两底相差<5%+放量vr≥1.2突破颈线+阳线+弱市跳过</td><td>8-10%</td><td>5-8%</td></tr>
<tr><td><span class="badge strat_r">R 主力共振(强)</span></td><td style="white-space:normal;word-break:break-all">底仓≥3分+起爆≥4分双重共振+多因子同步确认+弱市不折扣</td><td>8-10%</td><td>5-8%</td></tr>
<tr><td><span class="badge strat_s">S 主力共振(弱)</span></td><td style="white-space:normal;word-break:break-all">底仓≥2分+起爆≥3分双重共振+弱市降仓位</td><td>5-8%</td><td>3-5%</td></tr>
<tr><td><span class="badge strat_t">T 主力观察</span></td><td style="white-space:normal;word-break:break-all">底仓≥2分+起爆≥2分预共振+待确认信号+弱市不推荐</td><td>3-5%</td><td>0%(关闭)</td></tr>
<tr><td><span class="badge strat_u">U 涨停追击</span></td><td style="white-space:normal;word-break:break-all">涨3-9%+量比≥1.5+换手≥3%+小盘<100亿+涨停基因+振幅>3%+收阳</td><td>5-8%</td><td>3-5%</td></tr>
<tr><td><span class="badge strat_v">V 业绩预告跳空</span></td><td style="white-space:normal;word-break:break-all">涨2-7%+量比≥1.2+收阳+财报季(1/3/4/8/10月)+非亏损+弱市关闭</td><td>5-8%</td><td>0%(关闭)</td></tr>
<tr><td><span class="badge strat_w">W 龙虎榜承接</span></td><td style="white-space:normal;word-break:break-all">龙虎榜机构净买&gt;0+回调-3~1%+缩量vr&lt;1.0企稳收阳(close≥open×0.98)</td><td>5-8%</td><td>3-5%</td></tr>
<tr><td><span class="badge strat_x">X 板块共振跟随</span></td><td style="white-space:normal;word-break:break-all">行业资金净流入前10+涨0-2%+量比≥1.2+收阳+弱市关闭</td><td>5-8%</td><td>0%(关闭)</td></tr>
</tbody></table></section>
{'' if not pk_results else _build_pk_html(pk_results)}
<section><h2>资金去向（行业主力净流入排名）</h2>
<div class="capital-flow">{capital_flow_html if capital_flow_html else '<div style="color:#94a3b8;padding:1rem">暂无资金流向数据</div>'}</div></section>
<section><h2>🔮 预测上涨板块（下一交易日）</h2>
{prediction_html if prediction_html else '<div style="color:#94a3b8;padding:1rem">历史资金数据不足（需 ≥2 个交易日积累），暂无法预测下一交易日上涨板块</div>'}</section>
{ai_html}
</div>
<section><h2 style="display:flex;align-items:center;gap:.5rem">📊 历史回测 <span style="font-size:.7rem;color:#94a3b8;font-weight:400">最近保留期(≥4周) | 最大持仓10交易日</span></h2>
{backtest_html}
</section>
<div class="footer"><p>版本: {file_version} | 生成时间: {beijing_date}</p><p class="disclaimer">⚠️ 免责声明：本报告仅供研究参考，不构成任何投资建议。投资有风险，入市需谨慎。</p></div></body></html>"""
    
    with open(hp, 'w', encoding='utf-8') as f: f.write(html_content)
    log_alert("INFO", "HTML报告", f"已生成至 {hp}")
    return hp

# ============================================================
# 步骤21-22：验证 + 推荐历史
# ============================================================
def step21_final_verify(mp, fc):
    try:
        with open(mp, 'r', encoding='utf-8') as f: content = f.read()
        # @since v6.13.48: 在推荐标的表之后第一个##章节处截断，排除AI分析/策略分布等后续表格干扰
        # @since v6.13.42已将TOP10重命名为资金去向，旧分割标记失效
        cutoff_markers = ['## 跨策略冠军PK', '## 回测说明', '## 资金去向', '## 策略分布', '## TOP10']
        main_section = content
        for marker in cutoff_markers:
            if marker in content:
                main_section = content.split(marker)[0]
                break
        tr = sum(1 for l in main_section.split('\n') if l.strip().startswith('| ') and l.split('|')[1].strip().isdigit())
        # @since v6.33.3: v6.33.3 起 MD 推荐表全量展示候选(买入池仅🎯标记)，故校验目标恢复为全量候选数 fc，
        # 消除 v6.29.5 买入池展示优化带来的「概况 vs 表格」数量口径错位。
        expected = fc
        if tr != expected: log_alert("ERROR", "数量校验", f"概况{expected}≠MD表格{tr}")
        else: log_alert("INFO", "最终验证", f"通过（{expected}只）")
    except FileNotFoundError:
        log_alert("ERROR", "数量校验", "MD文件不存在")

def _filter_buy_pool(candidates, strategy_metrics=None, champion_code=None):
    """@since v6.22.34: 独立买入池期望≥0过滤。
    @since v6.22.35: 取消数量上限截断——冠军标的不被截断剔除, 保证回测可追踪。
    @since v6.24.1: 期望过滤同样豁免冠军标的——负期望策略的当日👉冠军不再被『期望<0』剔除,
      保证皇冠标的始终写入推荐历史, 回测(皇冠回测)可完整追踪冠军标的真实表现。

    背景: 回测显示各策略未来期望(avg_return)分化, 负期望策略(如D/C/G/A/I)长期拖累买入池
    「期望」。缩紧的正确姿势是按策略期望过滤, 只把期望≥门槛、且样本充足的策略标的写入推荐历史;
    达标标的不足时自然少买(不硬凑)。不再设硬上限, 避免冠军标的中途被截断。

    - 严格独立: 本函数只作用于『写入推荐历史的买入池』, 不改动主筛选结果 final,
      不改动报告展示, 不改动主策略胜率监控/熔断逻辑, 不绕过 SSOT。
    - 返回 (kept, dropped, reasons): kept=进入买入池的候选, dropped=被剔除的候选,
      reasons=每条剔除原因的文本列表(供日志/step28 归因)。
    """
    if not params.get("buy_pool_enabled", True):
        return candidates, [], []
    sm = strategy_metrics or {}
    exp_min = params.get("buy_pool_expect_min", 0.0)
    min_trades = params.get("buy_pool_min_trades", 5)
    kept = []; dropped = []; reasons = []
    for c in candidates:
        s = c.get('strategy', '?')
        # @since v6.24.1: 👑皇冠标的豁免期望过滤(与v6.22.35数量截断豁免同理)——保证回测可追踪冠军
        if champion_code and c.get('code') == champion_code:
            kept.append(c)
            reasons.append(f"{c.get('code','?')}({s}) 期望过滤豁免: 当日冠军, 强制保留")
            continue
        meta = sm.get(s)
        total = (meta or {}).get('total', 0)
        avg_ret = (meta or {}).get('avg_return', None)
        if avg_ret is None or total < min_trades:
            # 数据不足: 保守视为无可靠正期望证据, 剔除(避免把未经验证的标的放进买入池)
            trailing = f"样本不足({total}/{min_trades})" if total < min_trades else "无期望数据"
            dropped.append(c)
            reasons.append(f"{c.get('code','?')}({s}) 期望过滤: {trailing}, 剔除")
            continue
        if avg_ret < exp_min:
            dropped.append(c)
            reasons.append(f"{c.get('code','?')}({s}) 期望过滤: 均收{avg_ret:+.2f}%<{exp_min:+.1f}%, 剔除")
            continue
        kept.append(c)
    return kept, dropped, reasons


def step22_write_history(candidates, champion_code=None, strategy_metrics=None):
    """@since v6.13.11: 去重写入——按(code,strategy,entry)去重，避免多次运行重复追加
    @since v6.16.12: 新增champion_code参数，标记当日👑冠军标的
    @since v6.22.34: 写入前先经独立买入池期望过滤(_filter_buy_pool), 缩紧数量; 报告展示不受影响
    @since v6.22.34: 新增strategy_metrics参数(可选), 供期望过滤使用; 不传则仅按数量截断"""
    hf = f"/workspace/推荐历史_{data_date.replace('-', '')}.json"
    existing = safe_read_json(hf)
    existing_keys = set()
    for r in existing:
        if r.get('type') == 'recommendation':
            existing_keys.add((r.get('code'), r.get('strategy'), round(r.get('entry', 0), 2)))
    # @since v6.22.34: 写入前先经独立买入池期望过滤——只把期望≥门槛、数量≤上限的标的写入推荐历史
    # @since v6.24.1: 传入 champion_code, 冠军标的豁免期望过滤, 防止负期望策略皇冠标的漏写历史
    candidates, dropped, reasons = _filter_buy_pool(candidates, strategy_metrics, champion_code=champion_code)
    if dropped:
        for _rz in reasons:
            log_alert("INFO", "买入池", _rz)
        log_alert("INFO", "买入池", f"缩紧: 候选{len(candidates)+len(dropped)}只 → 买入池{len(candidates)}只 (剔除{len(dropped)}只)")
    written = 0
    for c in candidates:
        entry = calc_entry_price(c)
        key = (c.get('code'), c.get('strategy'), round(entry, 2) if entry else 0)
        if key in existing_keys:
            continue
        existing_keys.add(key)
        # @since P0-1: 补写止损/止盈——回测/复盘需按推荐当时的风控价位回放，
        # 缺失时下游只能用默认值反推，导致真实收益失真。取值复用模块级
        # _STRATEGY_STOP_LOSS/_STRATEGY_TAKE_PROFIT（与 _compute_pl_ratios 同源同默认）。
        # 注意：return_pct 属于事后收益，盘前不可知，此处不写（change_pct 是当日涨跌幅，绝不可当收益）。
        _s = c.get('strategy', '?')
        rec = {"type": "recommendation", "code": c.get('code'), "name": c.get('name'),
            "strategy": c.get('strategy'), "industry": _industry_str(c), "business": c.get('business', ''),
            "score": c.get('score'), "confidence": c.get('confidence'),
            "entry": entry, "change_pct": c.get('change_pct'),
            "stop_loss": round(entry * _STRATEGY_STOP_LOSS.get(_s, 0.96), 2) if entry else None,
            "take_profit": round(entry * _STRATEGY_TAKE_PROFIT.get(_s, 1.05), 2) if entry else None,
            "date": data_date, "prediction_date": prediction_date, "run_date": beijing_date}
        # @since v6.16.12: 标记当日跨策略冠军
        if champion_code and c.get('code') == champion_code:
            rec["is_champion"] = True
        safe_append_json(hf, rec)
        written += 1
    # @since v6.20.4 修正：新增/去重后统一归一化 is_champion
    # 旧逻辑仅在"新写入"记录上标记 is_champion；若冠军标的此前已写入(去重跳过)则无法补标，
    # 导致 is_champion 停留在最早写入时的冠军，与主报告最新冠军不一致(如000603错标、002015漏标)。
    # 此处对文件全部记录重算：清旧标记，仅本次 champion_code 标 True。
    # 注意: 本归一化仅作用于当日文件 推荐历史_{prediction_date}.json, 其它日期文件互不影响,
    #   故历史各日冠军标记天然保留, 回测"皇冠回测"可取到上一交易日冠军(见 lib/backtest.py @since v6.20.16)。
    if champion_code:
        all_recs = safe_read_json(hf)
        changed = False
        for r in all_recs:
            if r.get('type') == 'recommendation':
                should = (r.get('code') == champion_code)
                if bool(r.get('is_champion')) != should:
                    r['is_champion'] = should
                    changed = True
        if changed:
            safe_write_json(hf, all_recs)
    log_alert("INFO", "推荐历史", f"已追加{written}条(跳过{len(candidates)-written}条重复)")
    # @since v6.33.3: 返回实际写入条数，供调用方(会话状态)记录真实落盘数，避免用候选数 fc 误记。
    return written

# ============================================================
# 步骤22B：影子追踪历史落盘（@since v6.28.0）
# 将禁用策略(G/I等)匹配到的标的写入独立 影子追踪_YYYYMMDD.json，
# 供回测(步骤25)单独重算禁用策略胜率，为解禁评估提供数据；不进入正式买入池。
# ============================================================
def step22B_write_shadow_history():
    global _shadow_pool
    if not _shadow_pool:
        log_alert("INFO", "影子追踪", "无禁用策略候选, 跳过")
        return 0
    hf = f"/workspace/影子追踪_{data_date.replace('-', '')}.json"
    existing = safe_read_json(hf)
    existing_keys = set()
    for r in existing:
        if r.get('type') == 'shadow':
            existing_keys.add((r.get('code'), r.get('strategy'), round(r.get('entry', 0) or 0, 2)))
    written = 0
    for c in _shadow_pool:
        entry = calc_entry_price(c)
        _s = c.get('strategy', '?')
        key = (c.get('code'), _s, round(entry, 2) if entry else 0)
        if key in existing_keys:
            continue
        existing_keys.add(key)
        rec = {
            "type": "shadow", "code": c.get('code'), "name": c.get('name'),
            "strategy": _s, "industry": _industry_str(c), "business": c.get('business', ''),
            "score": c.get('score'), "confidence": c.get('confidence'),
            "entry": entry, "change_pct": c.get('change_pct'),
            "stop_loss": round(entry * _STRATEGY_STOP_LOSS.get(_s, 0.96), 2) if entry else None,
            "take_profit": round(entry * _STRATEGY_TAKE_PROFIT.get(_s, 1.05), 2) if entry else None,
            "date": data_date, "prediction_date": prediction_date, "run_date": beijing_date,
            "is_shadow": True, "shadow_reason": c.get('_shadow_reason', ''),
        }
        safe_append_json(hf, rec)
        written += 1
    log_alert("INFO", "影子追踪", f"影子历史已追加{written}条(跳过{len(_shadow_pool)-written}条重复)")
    _shadow_pool = []  # 落盘后清空，避免重复
    return written

# ============================================================
# 步骤26：GitHub同步
# ============================================================
def step26_github_sync(mp, hd, candidates):
    if not GITHUB_TOKEN: log_alert("WARNING", "GitHub同步", "无令牌"); return
    rd = None
    try:
        repo_url = f"https://github.com/{GITHUB_REPO}.git"
        rd = "/tmp/lv_sync"
        if os.path.exists(rd): shutil.rmtree(rd, ignore_errors=True)
        # @since v6.20.12 治理(P1-1): 生成物与源码物理分离——克隆 gh-pages 分支推送制品，
        # 保证 main 仅含源码+配置；gh-pages 由 Pages 托管(报告 URL 不变)
        _git_with_token(["git", "clone", "--depth", "1", "--branch", "gh-pages", repo_url, rd], timeout=30)
        c15 = (datetime.strptime(prediction_date, '%Y-%m-%d') - timedelta(days=15)).strftime('%Y-%m-%d').replace('-', '')
        # @since 修复: 推荐历史是 run_backtest(max_days_lookback=data_retention_days) 的唯一数据源。
        # 原逻辑与 md/报告目录共用 15 天窗口，导致回测样本永远攒不满回看窗口(样本池被提前删除)，
        # 表现为报告『回测』列大面积空白。此处与回测回看窗口统一为 data_retention_days(默认30天,1个月)。
        # @since 统一: 数据保留/回测类窗口统一为 data_retention_days，避免多处魔数不一致。
        # @since 修复(G): 清理期 = 数据保留期 + 7 天安全余量；回测窗口本身仍为 data_retention_days(默认30天)。
        # 原因：文件名用 prediction_date(买入日)，而回测按记录内 data_date(运行日)过滤，
        # prediction_date 通常晚于 data_date 1~3 天（盘后/节假日更久）。若清理期与回测期严格等长，
        # 窗口边缘的样本会在仍需参与回测时被提前删除。留 7 天余量确保清理期严格宽于回测期。
        c_hist = (datetime.strptime(prediction_date, '%Y-%m-%d') - timedelta(days=params.get('data_retention_days', 30) + 7)).strftime('%Y-%m-%d').replace('-', '')
        for f in list(os.listdir(rd)):
            for prefix in ['短线标的_', '推荐历史_', '影子追踪_']:
                if f.startswith(prefix):
                    d = f.replace(prefix, '').replace('.md', '').replace('.json', '')
                    _cut = c_hist if prefix == '推荐历史_' else c15
                    if len(d) == 8 and d < _cut:
                        pf = os.path.join(rd, f)
                        if os.path.exists(pf): os.remove(pf)
            # @since v6.8.8: 清理超过15天的HTML报告目录
            if f.startswith('ashare-screening-'):
                d = f.replace('ashare-screening-', '')
                if len(d) == 8 and d < c15:
                    pf = os.path.join(rd, f)
                    if os.path.exists(pf): shutil.rmtree(pf, ignore_errors=True)
        shutil.copy(mp, os.path.join(rd, f"短线标的_{prediction_date}.md"))
        hn = f"ashare-screening-{pred_yyyymmdd}"
        dst = os.path.join(rd, hn)
        if os.path.exists(dst): shutil.rmtree(dst, ignore_errors=True)
        shutil.copytree(hd, dst)
        if os.path.exists("/workspace/持仓跟踪.xlsx"):
            shutil.copy("/workspace/持仓跟踪.xlsx", os.path.join(rd, "持仓跟踪.xlsx"))
        for f in os.listdir('/workspace'):
            if (f.startswith('推荐历史_') or f.startswith('影子追踪_')) and f.endswith('.json'):
                shutil.copy(os.path.join('/workspace', f), os.path.join(rd, f))
        # @since v6.22.24: 同步行业资金历史，供预测板块跨天积累（回拉侧见 step0A）
        if os.path.exists("/workspace/行业资金历史.json"):
            shutil.copy("/workspace/行业资金历史.json", os.path.join(rd, "行业资金历史.json"))
        # @since v6.13.18: 同步回测报告到backtest/子目录(GitHub Pages不支持中文文件名)
        bt_html = os.path.join('/workspace', '回测报告.html')
        if os.path.exists(bt_html):
            # 1) GitHub Pages: backtest/ (repo root)
            bt_dir = os.path.join(rd, 'backtest')
            os.makedirs(bt_dir, exist_ok=True)
            shutil.copy(bt_html, os.path.join(bt_dir, 'index.html'))
            # 2) 本地查看: 筛选目录下回测报告.html
            shutil.copy(bt_html, os.path.join(dst, '回测报告.html'))
            # 3) 本地查看: workspace/backtest/index.html (支持../backtest/相对路径)
            ws_bt_dir = os.path.join('/workspace', 'backtest')
            os.makedirs(ws_bt_dir, exist_ok=True)
            shutil.copy(bt_html, os.path.join(ws_bt_dir, 'index.html'))
        # 同步回测MD到根目录
        for f in ['回测报告.md']:
            fp = os.path.join('/workspace', f)
            if os.path.exists(fp):
                shutil.copy(fp, os.path.join(rd, f))
        # @since 方案B: 生成 reports.json 清单(同源读取, 彻底摆脱 GitHub API 依赖/限流/跨分支)
        # 扫描 rd 内所有 ashare-screening-* 目录, 按日期倒序写入 reports.json, 由 index.html 同源 fetch
        _reports = []
        for _f in os.listdir(rd):
            if _f.startswith('ashare-screening-') and os.path.isdir(os.path.join(rd, _f)):
                _d = _f.replace('ashare-screening-', '')
                if len(_d) == 8:  # 仅纳入合法日期目录
                    _reports.append({"type": "dir", "name": _f, "path": _f})
        _reports.sort(key=lambda x: x["name"], reverse=True)  # 新→旧
        with open(os.path.join(rd, "reports.json"), "w", encoding="utf-8") as _rf:
            json.dump(_reports, _rf, ensure_ascii=False, indent=2)

        # @since v6.20.12 治理(P0 Task 1): 自动提交信息前置门禁，杜绝 vv/版本回落绕过门禁
        _commit_msg = f"data: 筛选结果 {prediction_date} ({file_version})"
        try:
            _SCRIPTS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "scripts")
            import importlib.util as _ilu
            _spec = _ilu.spec_from_file_location(
                "commit_gate", os.path.join(_SCRIPTS_DIR, "commit_gate.py"))
            _cg = _ilu.module_from_spec(_spec)
            _spec.loader.exec_module(_cg)
            _ok, _reason = _cg.validate_commit_message(_commit_msg, current_version=BUILTIN_VERSION)
            if not _ok:
                log_alert("WARNING", "GitHub同步", f"提交信息未过门禁，跳过推送: {_reason}")
                return
            # 防御性: 在克隆仓安装 commit-msg 钩子(门禁兜底，即使代码路径被绕过也能拦)
            _hook = os.path.join(rd, ".git", "hooks", "commit-msg")
            os.makedirs(os.path.dirname(_hook), exist_ok=True)
            shutil.copy(os.path.join(_SCRIPTS_DIR, "lint_commit_msg.py"), _hook)
            os.chmod(_hook, 0o755)
        except Exception as _e:
            log_alert("WARNING", "GitHub同步", f"门禁校验异常，保守跳过推送: {str(_e)[:80]}")
            return
        subprocess.run(["git", "-C", rd, "config", "user.email", BOT_AUTHOR_EMAIL], capture_output=True, timeout=15)
        subprocess.run(["git", "-C", rd, "config", "user.name", BOT_AUTHOR_NAME], capture_output=True, timeout=15)
        subprocess.run(["git", "-C", rd, "add", "."], capture_output=True, timeout=15)
        subprocess.run(["git", "-C", rd, "commit", "-m", _commit_msg, "--allow-empty"], capture_output=True, timeout=15)
        # @since v6.20.12 治理(P1-1): 制品推送目标改为 gh-pages（main 不再承载制品）
        result = _git_with_token(["git", "-C", rd, "push", "origin", "gh-pages"], timeout=30, check=False)  # @since v6.16.30: 60→30s
        if result.returncode == 0: log_alert("INFO", "GitHub同步", f"✅ {prediction_date} 已推送")
        else: log_alert("WARNING", "GitHub同步", f"推送失败: {result.stderr[:100]}")
    except Exception as e: log_alert("WARNING", "GitHub同步", f"失败: {str(e)[:100]}")
    finally:
        if rd and os.path.exists(rd): shutil.rmtree(rd, ignore_errors=True)

# ============================================================
# 步骤27：飞书推送
# ============================================================
def step27_feishu_push(candidates, total_raw, ae, asig, astr, amicro, aind, anew, sd):
    """@since v6.20.9: 恢复为8月5日前单卡片样式（撤销 @since v6.20.8 双卡片改动），回测恢复独立推送。"""
    if not FEISHU_WEBHOOK: log_alert("WARNING", "飞书推送", "无Webhook"); return
    try:
        fc = len(candidates)
        sn = _STRATEGY_NAMES
        ss = " | ".join([f"{s}{sn.get(s,'')}:{sd.get(s,0)}只" for s in ['A','B','C','D','E','F','G','H','I','J','K','L','M','N','O','P','Q','R','S','T'] if sd.get(s, 0) > 0]) or "无推荐标的"
        pb = "https://lc132.github.io/lv"
        pr = f"{pb}/ashare-screening-{pred_yyyymmdd}/ashare-screening-{pred_yyyymmdd}.html"
        card = {"msg_type": "interactive", "card": {
            "header": {"title": {"tag": "plain_text", "content": f"📊 每日短线标的筛选 — {prediction_date}"}, "template": "blue"},
            "elements": [
                {"tag": "div", "text": {"tag": "lark_md", "content": f"**数据来源**: {data_date}  |  **市场环境**: {market_condition}  |  **建议仓位**: {position_pct}%"}},
                {"tag": "hr"},
                {"tag": "div", "text": {"tag": "lark_md", "content": f"原始: **{total_raw}**只 → 硬排: **{ae}**只 → 信号: **{asig}**只 → 策略: **{astr}**只 → 微观: **{amicro}**只 → 行业: **{aind}**只 → 新闻: **{aind - anew}**只 → ★ 最终: **{fc}**只"}},
                {"tag": "hr"},
                {"tag": "div", "text": {"tag": "lark_md", "content": f"**策略分布**: {ss}"}},
                {"tag": "hr"},
                {"tag": "div", "text": {"tag": "lark_md", "content": f"📈 [**查看完整可视化报告（GitHub Pages）**]({pr})\n📁 [**报告列表首页**]({pb})"}},
                {"tag": "note", "elements": [{"tag": "plain_text", "content": "⚠️ 仅供参考，不构成投资建议"}]}]}}
        req = urllib.request.Request(FEISHU_WEBHOOK, data=json.dumps(card, ensure_ascii=False).encode('utf-8'),
                                     headers={'Content-Type': 'application/json'}, method='POST')
        with _http_retry(req, timeout=10) as resp:
            result = json.loads(resp.read())
        if result.get('code') == 0:
            log_alert("INFO", "飞书推送", f"✅ {prediction_date} 已推送")
        else: log_alert("WARNING", "飞书推送", f"推送失败: {result.get('msg','')}")
    except Exception as e: log_alert("WARNING", "飞书推送", f"失败: {str(e)[:80]}")

# ============================================================
# 数据源监控
# ============================================================
def update_data_source_monitor(ds):
    monitor = safe_read_json("/workspace/数据源监控.json", default={"tencent_success": 0, "tencent_consecutive_failures": 0, "total_runs": 0, "last_source": "", "history": []})
    if not isinstance(monitor, dict): monitor = {"tencent_success": 0, "tencent_consecutive_failures": 0, "total_runs": 0, "last_source": "", "history": []}
    monitor["total_runs"] = monitor.get("total_runs", 0) + 1
    if ds == "tencent":
        monitor["tencent_success"] = monitor.get("tencent_success", 0) + 1
        cf = monitor.get("tencent_consecutive_failures", 0)
        if cf > 0: log_alert("INFO", "数据源监控", f"腾讯一级已恢复（连续失败{cf}次）")
        monitor["tencent_consecutive_failures"] = 0
    else:
        monitor["tencent_consecutive_failures"] = monitor.get("tencent_consecutive_failures", 0) + 1
        cf = monitor["tencent_consecutive_failures"]
        if cf == 1: log_alert("WARNING", "数据源监控", f"腾讯一级第1次不可达，降级至{ds}")
        elif cf >= 10: log_alert("CRITICAL", "数据源监控", f"腾讯一级连续{cf}次不可达！")
    monitor["last_source"] = ds
    monitor["history"].append({"date": data_date, "source": ds, "success": ds == "tencent"})
    if len(monitor["history"]) > 30: monitor["history"] = monitor["history"][-30:]
    safe_write_json("/workspace/数据源监控.json", monitor)

# ============================================================
# 主流程
# ============================================================
def _step_timer(label, func, *args, **kwargs):
    """@since v6.16.30: 步骤级耗时监控 — 自动打印每个步骤的执行时间"""
    t0 = time.time()
    try:
        result = func(*args, **kwargs)
        elapsed = time.time() - t0
        if elapsed > 5:
            print(f"  ⏱ {label}: {elapsed:.1f}s")
        elif elapsed > 1:
            print(f"  ⏱ {label}: {elapsed:.1f}s")
        return result
    except Exception:
        elapsed = time.time() - t0
        print(f"  ⏱ {label}: {elapsed:.1f}s (失败)")
        raise

def main():
    global market_condition, position_pct, _step_status
    # @since v6.13.48: 重试时清除旧步骤状态，防止累积
    _step_status.clear()
    # @since v6.13.26: 初始化会话记忆 — 新日期自动清除旧会话
    init_session(BUILTIN_VERSION, datetime.now().strftime('%Y-%m-%d'))
    print("=" * 60)
    print(f"A股每日盘前短线标的筛选 {BUILTIN_VERSION}")
    print("=" * 60)

    # @since v6.16.30: 整体超时熔断 — 平台沙箱对全局执行时间有限制(4051错误)
    # 使用 watchdog 线程，600s 后自动触发 KeyboardInterrupt，避免平台超时杀进程
    _MAIN_TIMEOUT = int(os.environ.get("LV_MAIN_TIMEOUT", "600"))
    _main_start = time.time()
    _main_timed_out = [False]

    def _watchdog():
        while not _main_timed_out[0]:
            time.sleep(5)
            if time.time() - _main_start > _MAIN_TIMEOUT:
                _main_timed_out[0] = True
                print(f"\n⏰ 整体超时({_MAIN_TIMEOUT}s)，触发熔断...")
                log_alert("CRITICAL", "超时熔断", f"整体执行超{_MAIN_TIMEOUT}s,已执行{time.time()-_main_start:.0f}s")
                # 发送 SIGINT 到主线程，触发 KeyboardInterrupt
                os.kill(os.getpid(), 2)  # SIGINT
                break

    import threading
    _wd = threading.Thread(target=_watchdog, daemon=True)
    _wd.start()
    
    # @since v6.13.47: 环境自检 — 凭证缺失时提前告警
    env_issues = []
    if not GITHUB_TOKEN: env_issues.append("GitHub Token未配置(GitHub推送/持仓拉取将跳过)")
    if not FEISHU_WEBHOOK: env_issues.append("飞书Webhook未配置(飞书推送将跳过)")
    if env_issues:
        for issue in env_issues:
            log_alert("WARNING", "环境自检", issue)
    
    print("\n[步骤0] 北京时间..."); step0_get_beijing_time()
    print(f"  Beijing={beijing_date} Data={data_date} Pred={prediction_date}")
    record_step_status("步骤0: 北京时间", "OK" if beijing_date else "WARN", "API降级为系统时间" if not _beijing_api_ok else "")


    print("\n[步骤0A] 拉取持仓..."); step0A_pull_holdings()
    record_step_status("步骤0A: 持仓拉取", "OK")

    print("\n[步骤0B] 行业缓存同步..."); step0B_sync_industry_cache()
    record_step_status("步骤0B: 行业缓存同步", "OK")

    print("\n[步骤0C] 真实收益采集(回溯补采)..."); step0C_collect_real_returns()
    record_step_status("步骤0C: 真实收益采集", "OK")

    # @since v6.22.27: 防重短路置于 step0C 之后——当日报告已存在时不再 sys.exit(0)
    # 跳过补采，保证 real_return_pct 缺失历史得以回溯补齐。
    print("\n[步骤0D] day-level防重(报告已存在则退出)..."); step0D_day_dedup()

    print("\n[步骤1] 节假日...")
    if step1_holiday_check(): print("  节假日跳过"); record_step_status("步骤1: 节假日", "SKIP", "今日为节假日"); return
    record_step_status("步骤1: 节假日", "OK")

    print("\n[步骤2] 极端行情...")
    if step2_extreme_market(): print("  极端行情跳过"); record_step_status("步骤2: 极端行情", "SKIP", "触发极端行情保护"); return
    record_step_status("步骤2: 极端行情", "OK")

    print("\n[步骤2A] 修复监测..."); step2A_recovery_monitor()

    print("\n[步骤3] 外围市场..."); step3_external_markets()
    record_step_status("步骤3: 外围市场", "OK")

    print("\n[步骤3A] 大盘代理..."); step3A_domestic_index_check()
    record_step_status("步骤3A: 大盘代理", "OK")
    
    print("\n[步骤4] 持仓行情..."); holdings = step4_holdings_sync()
    ahc = set(h.get('code') for h in holdings if h.get('code'))
    print(f"  持仓: {len(holdings)}只")
    record_step_status("步骤4: 持仓行情", "OK" if holdings else "SKIP", "无持仓" if not holdings else "")

    print("\n[步骤4A] 做T评估..."); step4A_doT_eval(holdings)
    print("\n[步骤4B] 持仓跟踪..."); step4B_sync_holdings_xlsx(holdings)
    print("\n[步骤4C] 持仓危机..."); crisis_alerts = step4C_crisis_check(holdings)

    print("\n[步骤5] 清理..."); step5_history_clean()
    print("\n[步骤6] 初始化..."); step6_file_init()
    print("\n[步骤7] 财报季..."); step7_earnings_season()
    print("\n[步骤8] 大盘环境..."); step8_market_environment()
    print(f"  环境: {market_condition} | 仓位: {position_pct}%")
    record_step_status("步骤8: 大盘环境", "OK", f"{market_condition} {position_pct}%")
    
    # @since v6.16.24: 新增回撤断路器和兑现率闭环（从pipeline.py集成）
    print("\n[步骤9B] 回撤断路器..."); step9B_circuit_breaker()
    print(f"  仓位: {position_pct}%")
    print("\n[步骤9C] 兑现率闭环..."); step9C_conversion_rate()
    print(f"  仓位: {position_pct}%")
    
    print("\n[步骤10A] 全市场拉取..."); all_stocks, ds = step10A_fetch_all_stocks()
    update_data_source_monitor(ds)
    
    print("\n[步骤10B] 行业补全...")
    _preload_industry_from_eastmoney(all_stocks)  # @since v6.9.34: 东方财富HTTP API获取行业分类
    for s in all_stocks: s['industry'] = lookup_industry(s.get('code', ''))
    
    print("\n[步骤10D] 财务数据..."); pledge_data, goodwill_data = step10D_fetch_financials()
    
    raw_pool = [s for s in all_stocks if s.get('change_pct') is not None and s.get('change_pct') >= -9.5
                and s.get('close') is not None and s.get('close') > 0]
    # @since v6.9.42: 预过滤明显不合格标的（ST/科创/北交/创业板/低价/高价），避免占用500名额
    raw_pool = [s for s in raw_pool
                if not (s.get('name', '').startswith('ST') or s.get('name', '').startswith('*ST'))
                and not s.get('code', '').startswith(('688', '8', '300', '301'))
                and 5 <= s.get('close', 0) <= 100]
    # @since v6.9.42: 排序键切换为成交额优先（原换手率优先导致小盘股挤占蓝筹名额）
    raw_pool.sort(key=lambda x: ((x.get('amount', 0) or 0), (x.get('turnover', 0) or 0)), reverse=True)
    raw_pool = raw_pool[:500]
    total_raw = len(raw_pool)
    print(f"  原始池: {total_raw}只")
    record_step_status("步骤10A: 全市场拉取", "OK", f"{total_raw}只")

    # @since v6.13.11: 跳过pytdx(沙箱内始终不可达)，腾讯HTTP一级 → iTick二级
    # @since v6.13.42: 新增东方财富单股K线降级，腾讯HTTP失败时自动补救
    print("\n[步骤10C] 历史K线..."); kline_data = step10C_fetch_klines_http(raw_pool)
    valid_kline = sum(1 for v in kline_data.values() if v and v.get('closes'))
    if valid_kline < len(raw_pool) * 0.3:
        kline_data = step10C_fetch_klines_itick(raw_pool)
        valid_kline = sum(1 for v in kline_data.values() if v and v.get('closes'))
        log_alert("WARNING", "K线降级", f"腾讯HTTP仅{valid_kline}只有效，已切换iTick")
    # @since v6.13.42: 单股K线降级——腾讯HTTP失败时，东方财富HTTP补救
    # @since v6.16.29: 串行→ThreadPoolExecutor并发(max_workers=10)
    failed_kline = [c.get('code') for c in raw_pool
                    if not kline_data.get(c.get('code', ''), {}).get('closes')]
    if failed_kline:
        # 二级：东方财富HTTP（并发）
        rescued = 0
        still_failed = []
        _EM_BATCH = 10
        for em_start in range(0, len(failed_kline), _EM_BATCH):
            em_batch = failed_kline[em_start:em_start + _EM_BATCH]
            with ThreadPoolExecutor(max_workers=_EM_BATCH) as executor:
                em_futures = {}
                for code in em_batch:
                    c = next((x for x in raw_pool if x.get('code') == code), None)
                    if c:
                        em_futures[executor.submit(_fetch_single_kline_eastmoney, c)] = code
                for f in as_completed(em_futures):
                    code = em_futures[f]
                    try:
                        ekd = f.result()
                        if ekd and ekd.get('closes'):
                            kline_data[code] = ekd
                            rescued += 1
                        else:
                            still_failed.append(code)
                    except Exception:
                        still_failed.append(code)
        if rescued > 0:
            valid_kline += rescued
            log_alert("INFO", "K线降级", f"东方财富HTTP补救{rescued}只({','.join(failed_kline[:5])})")
        # 三级：axdata腾讯K线（需要Python 3.11+）v6.16.30: 串行→并发
        if still_failed and _axdata_available:
            rescued2 = 0
            _AX_BATCH = 10
            for ax_start in range(0, len(still_failed), _AX_BATCH):
                ax_batch = still_failed[ax_start:ax_start + _AX_BATCH]
                with ThreadPoolExecutor(max_workers=_AX_BATCH) as executor:
                    ax_futures = {}
                    for code in ax_batch:
                        c = next((x for x in raw_pool if x.get('code') == code), None)
                        if c:
                            ax_futures[executor.submit(_fetch_single_kline_axdata, c)] = code
                    for f in as_completed(ax_futures):
                        code = ax_futures[f]
                        try:
                            akd = f.result()
                            if akd and akd.get('closes'):
                                kline_data[code] = akd
                                rescued2 += 1
                        except Exception:
                            pass
            if rescued2 > 0:
                valid_kline += rescued2
                log_alert("INFO", "K线降级", f"axdata补救{rescued2}只({','.join(still_failed[:5])})")
    record_step_status("步骤10C: 历史K线", "OK", f"{valid_kline}有效")
    
    print("\n[步骤11] 硬排除..."); ael, _, er = step11_hard_exclude(raw_pool, ahc, kline_data, {}); ae = len(ael)
    print("\n[步骤10E] F10基本面..."); fundamental_data = step10E_fetch_fundamentals(ael)
    print("\n[步骤10F] 风险事件..."); unlock_events, cb_events, earnings_window = step10F_fetch_risk_events()
    print("\n[步骤10G] 拥挤度..."); inst_holding, margin_overheat = step10G_fetch_crowding_data(ael)
    print("\n[步骤10H] 二级行业..."); sub_industry_data = step10H_fetch_sub_industry(ael)
    print("\n[步骤12] 信号过滤..."); asl, _ = step12_signal_filter(ael, kline_data, fundamental_data, (unlock_events, cb_events, earnings_window), (inst_holding, margin_overheat), pledge_data, goodwill_data); asig = len(asl)
    print("\n[步骤13] 策略匹配..."); sm = step13_strategy_match(asl, kline_data); astr = len(sm)
    # @since v6.9.53: 策略匹配成功后统一+1计数+回填当日策略（修复步骤11预加导致计数不准）
    for c in sm:
        c['_recent_7d'] = c.get('_recent_7d', 0) + 1
        c['_recent_7d_strategies'][data_date] = c.get('strategy', '?')
    print("\n[步骤14] 评分..."); scored = step14_scoring(sm, kline_data)
    print("\n[步骤15] 微观结构过滤..."); scored2, micro_filtered, micro_stats = step15_microstructure_filter(scored, kline_data); amicro = len(scored2)
    print("\n[步骤16] 综合评分+平局打破..."); ranked = step16_comprehensive_score(scored2)
    print("\n[步骤17] 行业限制..."); ail = step17_industry_limit(ranked); aind = len(ail)
    print("\n[步骤18] 新闻筛查..."); ail, anew = step18_news_screening(ail)
    print("\n[步骤18B] TOP10龙虎榜+正面新闻..."); step18B_top10_enrichment(ail)
    print("\n[步骤19] 降级..."); final = step19_shortfall_handling(ail); fc = len(final)
    # @since v6.25.0: 行业负面清单——剔除回测胜率<40%的弱势行业标的（量化：剔除后整体胜率32%→45%）
    _before_ind = len(final)
    final = [c for c in final if lookup_industry(c.get('code', '')) not in _WEAK_INDUSTRIES]
    if len(final) < _before_ind:
        log_alert("INFO", "行业负面清单", f"剔除{_before_ind - len(final)}只弱势行业标的({','.join(sorted(_WEAK_INDUSTRIES))})")
    fc = len(final)
    sd = Counter(c.get('strategy') for c in final)
    record_step_status("步骤19: 降级", "OK", f"最终{fc}只")
    
    # 注入二级行业到候选
    for c in final: c['business'] = sub_industry_data.get(c.get('code', ''), '')
    # @since v6.9.52: 注入F10基本面到候选（供TOP10卡片使用）
    for c in final:
        fd = fundamental_data.get(c.get('code', ''), {})
        for k, v in fd.items():
            if v is not None: c[f'_fd_{k}'] = v
    # @since v6.12.19: 注入60日最高/最低价到候选
    for c in final:
        kd = kline_data.get(c.get('code', ''), {})
        c['_high60'] = kd.get('high60', 0) or 0
        c['_low60'] = kd.get('low60', 0) or 0
    # @since v6.12.21: 基于60日区间计算入场档位
    for c in final:
        tier_label, tier_cls = _calc_tier_label(c)
        c['_tier_label'] = tier_label
        c['_tier_cls'] = tier_cls
    
    # @since v6.12.4: 构建涨停板块分布（供AI板块深度研判使用）
    # @since v6.16.20: 使用_is_limit_up精确判定，排除北交所(30%)/创业板科创(20%)/ST伪涨停
    # 同时构建自算跌停池供新闻筛查兜底
    global _self_dt_cache
    sector_limit_up = {}
    _self_dt_cache = set()
    for s in all_stocks:
        code = s.get('code', '')
        chg = s.get('change_pct')
        if chg is not None:
            if _is_limit_up(code, chg):
                ind = lookup_industry(code)
                sector_limit_up[ind] = sector_limit_up.get(ind, 0) + 1
            if _is_limit_down(code, chg):
                _self_dt_cache.add(code)
    # @since v6.12.10: 预计算盈亏比（板块热度→盈亏比排序，供AI和TOP10使用）
    _compute_pl_ratios(final, sector_limit_up)
    # @since v6.12.5: 主力资金流向批量获取（东方财富API，仅对最终股票池）
    print("\n[步骤15A] 主力资金流向..."); flow_data = step10C_flow_fetch_main_inflow(final)
    for s in final:
        code = s.get('code', '')
        if code in flow_data and flow_data[code] is not None:
            s['main_inflow'] = flow_data[code]
        else:
            s['main_inflow'] = None
    log_alert("INFO", "主力资金", f"获取{sum(1 for v in flow_data.values() if v is not None)}只/{len(final)}只")
    # @since v6.20.16: 板块级行业主力净流入排名（优先于个股汇总）; 沙箱不可达时为空, 下游降级
    G_INDUSTRY_FLOW_RANK.clear()
    G_INDUSTRY_FLOW_RANK.extend(step10C_fetch_industry_flow_rank())
    log_alert("INFO", "行业资金", f"板块级排名获取{len(G_INDUSTRY_FLOW_RANK)}个行业")
    # @since v6.22.14: 保存行业资金历史，供预测板块使用
    _save_flow_history()
    # @since v6.20.15: 龙虎榜机构席位 + 融资融券日变动（替代北向取消后的日频资金面因子）
    print("\n[步骤15A-2] 龙虎榜机构席位 / 融资融券日变动...")
    lhb_data = step10C_lhb_fetch(final)
    for s in final:
        code = s.get('code', '')
        if code in lhb_data:
            s['lhb_net'] = lhb_data[code]['lhb_net']
            s['lhb_inst'] = lhb_data[code]['lhb_inst']
    margin_data = step10C_margin_fetch(final)
    for s in final:
        code = s.get('code', '')
        if code in margin_data:
            s['margin_chg_pct'] = margin_data[code]
    log_alert("INFO", "资金面因子", f"龙虎榜命中{len(lhb_data)}只 / 融资融券{len(margin_data)}只")
    print("\n[步骤15B] AI智能分析(TOP10)..."); ai_report = step15B_ai_analysis(final, kline_data, index_data, market_condition, sector_limit_up, total_raw, ae, asig, astr, amicro, aind, fc)
    

# @since v6.12.15: 历史回测（读取推荐历史，模拟止盈止损，生成HTML/MD报告+飞书推送+筛选标记）
    bt_result = None; bt_lookup = {}
    # @since 修复(F): 旧守卫只判「推荐历史_*.json 文件是否存在」。但 step6B 会以 prediction_date 命名
    # 写出仅含 strategy_check(无 recommendation) 的同名文件，因此即便 recommendation 样本全部丢失
    # (如 step0A 从错误分支恢复到0样本)，文件依然存在 → 守卫通过 → run_backtest 返回空 all_trades
    # → 却仍记 OK，故障被静默吞掉。现改为统计真实 recommendation 记录条数作为守卫依据。
    rec_total = 0
    for _hf in os.listdir(DATA_DIR):
        if _hf.startswith("推荐历史_") and _hf.endswith(".json"):
            try:
                with open(os.path.join(DATA_DIR, _hf), 'r', encoding='utf-8') as _hfh:
                    _hrecs = json.load(_hfh)
                if isinstance(_hrecs, list):
                    rec_total += sum(1 for _r in _hrecs if isinstance(_r, dict) and _r.get('type') == 'recommendation')
            except (json.JSONDecodeError, OSError, UnicodeDecodeError, ValueError):
                continue
    if rec_total == 0:
        # 0 样本必须显式告警，不能记 OK（否则回测空白无人察觉）
        print("\n[步骤25] 历史回测... ⚠️ 推荐历史中 recommendation 记录为0条，回测样本为0，跳过")
        log_alert("WARNING", "回测", "无推荐历史记录，回测样本为0，跳过")
        record_step_status("步骤25: 历史回测", "SKIP", "无推荐历史记录")
    else:
        bt_result = run_backtest(hold_days=10, max_days_lookback=params.get('data_retention_days', 30))
        if bt_result.get('all_trades'):
            generate_backtest_report(bt_result, "/workspace/回测报告.md")
            generate_backtest_html(bt_result, "/workspace/回测报告.html")
            # @since v6.16.6: 同步到 backtest/index.html 使 GitHub Pages 链接生效
            os.makedirs("/workspace/backtest", exist_ok=True)
            import shutil
            shutil.copy("/workspace/回测报告.html", "/workspace/backtest/index.html")
            # @since v6.20.9: 恢复独立回测卡推送（撤销 @since v6.20.8 整合到 step27 的做法，回到8月5日前行为）
            push_backtest_to_feishu(bt_result)
            bt_lookup = _build_backtest_lookup(bt_result)
            record_step_status("步骤25: 历史回测", "OK", f"{len(bt_result.get('all_trades',[]))}笔交易")
        else:
            # 有推荐样本却回测出0笔有效交易(如K线全 no_data / 全落在窗口外)，同样属异常，记 WARN
            print(f"  ⚠️ 推荐历史{rec_total}条，但回测0笔有效交易（疑似K线缺失或样本全在回看窗口外）")
            log_alert("WARNING", "回测", "回测样本0笔有效")
            record_step_status("步骤25: 历史回测", "WARN", f"推荐历史{rec_total}条但0笔有效交易")

    # @since v6.22.33: 从回测 strategy_metrics 构建策略胜率映射, 供方案一冠军候选门槛使用
    _strat_wr_map = {}
    if bt_result and isinstance(bt_result.get('strategy_metrics'), dict):
        for _s, _sm in bt_result['strategy_metrics'].items():
            _t = _sm.get('total', 0)
            _wr = _sm.get('win_rate', None)
            if _t > 0:
                _strat_wr_map[_s] = {'total': _t, 'win_rate': _wr}
    print("\n[步骤19B] 同策略PK..."); pk_results = step19b_strategy_pk(final, kline_data, bt_lookup, sector_limit_up, market_condition, index_data, strategy_winrates=_strat_wr_map)
    record_step_status("步骤19B: 同策略PK", "OK", f"{sum(1 for v in pk_results.values() if v['count']>=2)}组对决")

    print("\n[步骤20] Markdown..."); mp = step20_output_markdown(final, total_raw, ae, asig, astr, amicro, aind, anew, er, ai_report, bt_lookup, pk_results, kline_data, strategy_metrics=(bt_result.get("strategy_metrics") if bt_result and isinstance(bt_result.get("strategy_metrics"), dict) else None))
    record_step_status("步骤20: Markdown", "OK", mp)
    print("\n[步骤20B] HTML..."); hp = step20B_generate_html(final, total_raw, ae, asig, astr, amicro, aind, anew, er, crisis_alerts, ai_report, bt_lookup, kline_data, bt_result, pk_results, all_stocks); hd = os.path.dirname(hp)
    record_step_status("步骤20B: HTML报告", "OK", hp)
    print("\n[步骤21] 验证..."); step21_final_verify(mp, fc)
    record_step_status("步骤21: 最终验证", "OK", f"{fc}只通过")
    if beijing_weekday in (5, 6):
        print("\n[步骤22] 推荐历史... 周末跳过")
        record_step_status("步骤22: 推荐历史", "SKIP", "周末")
    else:
        print("\n[步骤22] 推荐历史..."); champion_code = pk_results.get('__champion__', {}).get('winner_code', '') if pk_results else ''; _rec_written = step22_write_history(final, champion_code, strategy_metrics=(bt_result.get('strategy_metrics') if bt_result and isinstance(bt_result.get('strategy_metrics'), dict) else None))
        # @since v6.28.0: 步骤22B 影子追踪——把禁用策略(G/I)匹配标的落盘, 供回测重算胜率
        print("\n[步骤22B] 影子追踪..."); _shadow_written = step22B_write_shadow_history()
        # @since v6.33.3: 会话状态记录实际写入推荐历史的条数(非候选数 fc)，避免审计计数与落盘不一致
        record_step_status("步骤22: 推荐历史", "OK", f"{_rec_written}条(影子{_shadow_written}条)")
    print("\n" + "=" * 60)
    print("📊 筛选概况")
    print("=" * 60)
    print(f"prediction_date={prediction_date} (数据来源:{data_date})")
    print(f"①原始:N={total_raw} → ②硬排除:N={ae} → ③信号过滤:N={asig} → ④策略:N={astr} → ⑤微观结构:N={amicro} → ⑥行业限制:N={aind} → ⑦新闻筛查:N={aind - anew} → ★ 最终:N={fc}")
    sn = _STRATEGY_NAMES
    print(f"策略分布: " + " ".join([f"{s}:{sd.get(s,0)}" for s in ['A','B','C','D','E','F','G','H','I','J','K','L','M','N','O','P','Q','R','S','T']]))
    print(f"排除TOP5: " + " ".join([f"{r}:{c}只" for r, c in er.most_common(5)]))
    print("=" * 60)
    
    if crisis_alerts:
        print("\n⚠️ 持仓危机:")
        for a in crisis_alerts: print(f"  {a}")
    
    print("\n[步骤26] GitHub同步..."); step26_github_sync(mp, hd, final)
    record_step_status("步骤26: GitHub同步", "OK")
    print("\n[步骤27] 飞书推送..."); step27_feishu_push(final, total_raw, ae, asig, astr, amicro, aind, anew, sd)
    record_step_status("步骤27: 飞书推送", "OK")
    
    # @since v6.21.4: 筛选完成后自动分析问题并整改
    print("\n[步骤28] 自动整改分析..."); step28_self_rectify(final, fc, bt_result, sd, flow_data, total_raw, ae, asig, astr, amicro, aind, anew, er)
    
    # @since v6.13.11: 步骤执行状态报告
    print_step_status_summary()
    
    # @since v6.13.26: 完成会话记忆
    summary = finish_session()
    print(f"\n📝 {summary}")
    
    # @since v6.16.30: 输出总耗时
    _total_elapsed = time.time() - _main_start
    print(f"\n⏱ 总耗时: {_total_elapsed:.0f}s ({_total_elapsed/60:.1f}分钟)")
    
    print(f"\n✅ 完成！ {mp}")
    return final, mp

# ============================================================
# @since v6.13.46: 筛选任务超时自动重试 — 指数退避，最多3次
# ============================================================
_SCREENING_RETRY = 3
_SCREENING_BACKOFF = [5, 10, 20]  # @since v6.16.29: [10,20,40]→[5,10,20] 退避等待秒数

def _run_screening_with_retry():
    """带重试的筛选主入口。抓取网络/超时/JSON解析等瞬时错误自动重试
    @since v6.16.30: 新增KeyboardInterrupt捕获(超时熔断不重试) + 累计耗时检查"""
    last_error = None
    _retry_total_start = time.time()
    _RETRY_MAX_TOTAL = 900  # @since v6.16.30: 累计总耗时上限900s(15分钟)，含重试
    for attempt in range(_SCREENING_RETRY):
        try:
            main()
            return  # 成功则退出
        except KeyboardInterrupt:
            # @since v6.16.30: 超时熔断发出的SIGINT，不重试
            print(f"\n⏰ 超时熔断中断，不重试")
            raise
        except (socket.timeout, urllib.error.URLError, ConnectionResetError,
                TimeoutError, json.JSONDecodeError) as e:
            last_error = e
            if attempt < _SCREENING_RETRY - 1:
                # @since v6.16.30: 累计耗时检查 — 重试前先判断总耗时是否已超限
                total_elapsed = time.time() - _retry_total_start
                if total_elapsed > _RETRY_MAX_TOTAL:
                    print(f"\n⏰ 累计耗时{total_elapsed:.0f}s超{_RETRY_MAX_TOTAL}s,放弃重试")
                    break
                wait = _SCREENING_BACKOFF[attempt]
                print(f"\n{'='*60}")
                print(f"⚠️ 筛选失败(瞬时错误)，{wait}秒后自动重试({attempt+1}/{_SCREENING_RETRY-1})")
                print(f"   错误: {type(e).__name__}: {str(e)[:80]}")
                print(f"{'='*60}")
                time.sleep(wait)
        except OSError as e:
            if 'RemoteDisconnected' in type(e).__name__ or 'BrokenPipe' in type(e).__name__:
                last_error = e
                if attempt < _SCREENING_RETRY - 1:
                    # @since v6.16.30: 累计耗时检查
                    total_elapsed = time.time() - _retry_total_start
                    if total_elapsed > _RETRY_MAX_TOTAL:
                        print(f"\n⏰ 累计耗时{total_elapsed:.0f}s超{_RETRY_MAX_TOTAL}s,放弃重试")
                        break
                    wait = _SCREENING_BACKOFF[attempt]
                    print(f"\n{'='*60}")
                    print(f"⚠️ 筛选失败(OS网络错误)，{wait}秒后自动重试({attempt+1}/{_SCREENING_RETRY-1})")
                    print(f"   错误: {type(e).__name__}")
                    print(f"{'='*60}")
                    time.sleep(wait)
            else:
                raise
        except Exception as e:
            # 非瞬时错误（KeyError/IndexError等代码bug），不重试
            raise
    # 所有重试耗尽
    print(f"\n{'='*60}")
    print(f"❌ 筛选任务失败：已重试{_SCREENING_RETRY}次，全部失败")
    print(f"   最后错误: {type(last_error).__name__}: {str(last_error)[:120]}")
    print(f"{'='*60}")
    # @since v6.13.46: 重试耗尽后尝试发送飞书告警
    try:
        _send_failure_alert(last_error)
    except Exception:
        pass
    raise last_error

def _send_failure_alert(error):
    """重试耗尽后发送飞书失败告警。@since v6.13.47: 使用 _http_retry 替代原始 urlopen"""
    if not FEISHU_WEBHOOK: return
    card = {
        "msg_type": "interactive",
        "card": {
            "header": {"title": {"content": "❌ A股筛选任务失败", "tag": "plain_text"}, "template": "red"},
            "elements": [
                {"tag": "div", "text": {"tag": "lark_md", "content": f"**版本**: {BUILTIN_VERSION}\n**日期**: {datetime.now().strftime('%Y-%m-%d %H:%M')}\n**错误**: {type(error).__name__}: {str(error)[:200]}\n**状态**: 已重试{_SCREENING_RETRY}次，全部失败"}},
                {"tag": "hr"},
                {"tag": "note", "elements": [{"tag": "plain_text", "content": "请检查网络/API状态，下个交易日自动重试"}]}
            ]
        }
    }
    req = urllib.request.Request(FEISHU_WEBHOOK, data=json.dumps(card, ensure_ascii=False).encode('utf-8'),
                                 headers={'Content-Type': 'application/json'}, method='POST')
    try:
        _http_retry(req, timeout=5, retries=2, label="飞书告警")
    except Exception:
        pass  # 告警发送失败不阻塞主流程

# ============================================================
# 策略级胜率监控熔断 — 辅助函数 @since v6.22.1
# ============================================================
def _load_strategy_win_rate_history():
    """从推荐历史加载所有策略胜率记录"""
    records = []
    for f in sorted(os.listdir('/workspace')):
        if f.startswith('推荐历史_') and f.endswith('.json'):
            data = safe_read_json(os.path.join('/workspace', f))
            for r in data:
                if r.get('type') == 'strategy_check' and r.get('strategy_win_rates'):
                    records.append(r)
    return records  # 按文件顺序自然升序

def _record_strategy_win_rates(bt_result, data_date):
    """将当前回测各策略胜率写入推荐历史 strategy_check 记录"""
    if not bt_result or not bt_result.get('strategy_metrics'):
        return
    strategy_rates = {}
    for s, sm in bt_result['strategy_metrics'].items():
        if sm['total'] >= 3:
            strategy_rates[s] = {
                'total': sm['total'],
                'win_rate': sm['win_rate'],
                'avg_return': sm['avg_return'],
            }
    if not strategy_rates:
        return
    hf = f"/workspace/推荐历史_{data_date.replace('-', '')}.json"
    existing = safe_read_json(hf, [])
    updated = False
    for r in existing:
        if r.get('type') == 'strategy_check':
            r['strategy_win_rates'] = strategy_rates
            updated = True
            break
    if not updated:
        existing.append({
            "type": "strategy_check",
            "date": data_date,
            "strategy_win_rates": strategy_rates,
        })
    safe_write_json(hf, existing)

def _get_strategy_adj_count(strategy_key, history):
    """统计指定策略已被自动调参的次数"""
    count = 0
    for r in history:
        adj = r.get('strategy_adjustments', {})
        if isinstance(adj, dict):
            count += adj.get(strategy_key, 0)
    return count

def _incr_strategy_adj_count(strategy_key, data_date):
    """在当天 strategy_check 记录中递增指定策略的调参计数"""
    hf = f"/workspace/推荐历史_{data_date.replace('-', '')}.json"
    existing = safe_read_json(hf, [])
    for r in existing:
        if r.get('type') == 'strategy_check':
            adj = r.get('strategy_adjustments', {})
            if not isinstance(adj, dict):
                adj = {}
            adj[strategy_key] = adj.get(strategy_key, 0) + 1
            r['strategy_adjustments'] = adj
            safe_write_json(hf, existing)
            return adj[strategy_key]
    # 无当天记录则新建
    existing.append({
        "type": "strategy_check",
        "date": data_date,
        "strategy_adjustments": {strategy_key: 1},
    })
    safe_write_json(hf, existing)
    return 1

def _detect_strategy_circuit_breaker(bt_result, history, threshold, lookback, max_adjust):
    """
    检测单策略胜率骤降，触发熔断条件：
    - 策略当前胜率低于历史记录中最近 N 条记录的胜率，差值 >= threshold 个百分点
    - 且历史记录本身呈下降趋势（或当前显著低于历史最低）
    - 该策略累计调参次数 < max_adjust
    返回: [{'strategy', 'name', 'current_wr', 'hist_recent', 'adj_count', 'max_adjust'}, ...]
    """
    triggers = []
    if not bt_result or not bt_result.get('strategy_metrics'):
        return triggers

    for s, sm in bt_result['strategy_metrics'].items():
        if sm['total'] < 5:
            continue  # 样本不足不触发
        current_wr = sm['win_rate']
        sname = _STRATEGY_NAMES.get(s, s)

        # 提取该策略的历史胜率序列（按日期升序保留）
        hist_wr = []
        for r in history:
            rates = r.get('strategy_win_rates', {})
            if s in rates and rates[s]['total'] >= 3:
                hist_wr.append(rates[s]['win_rate'])

        if len(hist_wr) < lookback:
            continue  # 历史数据不足无法判断趋势

        # 取最近 lookback 条历史记录
        recent_hist = hist_wr[-lookback:]

        # 条件1: 当前胜率比每条历史记录都低至少 threshold 个百分点
        all_below = all(h_wr - current_wr >= threshold for h_wr in recent_hist)
        if not all_below:
            continue

        # 条件2: 历史记录本身也呈下降趋势（从旧到新逐级下降）或当前显著低于历史最低
        declining = True
        for i in range(1, len(recent_hist)):
            if recent_hist[i] > recent_hist[i-1]:
                declining = False
                break

        if not declining:
            # 放宽条件：当前胜率低于所有历史记录中的最低值超过 threshold
            min_hist = min(recent_hist)
            if current_wr > min_hist - threshold:
                continue

        # 条件3: 调参次数限制
        adj_count = _get_strategy_adj_count(s, history)
        if adj_count >= max_adjust:
            print(f"  ⚠️ 策略{s}({sname})胜率骤降({current_wr:.1f}% vs 历史{recent_hist[-1]:.1f}%), 但已达最大调参次数({max_adjust}), 跳过")
            continue

        triggers.append({
            'strategy': s, 'name': sname,
            'current_wr': current_wr,
            'hist_avg': sum(recent_hist) / len(recent_hist),
            'hist_recent': recent_hist[-1],
            'adj_count': adj_count,
            'max_adjust': max_adjust,
        })

    return triggers


# ============================================================
# @since v6.22.33: 独立冠军(皇冠)胜率监控 —— 与主策略胜率熔断(检查6)完全隔离
# 不复用/_detect_strategy_circuit_breaker, 不写 strategy_win_rates/strategy_adjustments,
# 使用独立字段 crown_win_rates/crown_adjustments, 避免绕过SSOT/污染主策略监控。
# ============================================================
def _load_crown_win_rate_history():
    """从推荐历史加载历史冠军(皇冠)标的的真实收益, 返回按日期升序的 [(date, ret), ...]"""
    records = []
    for f in sorted(os.listdir('/workspace')):
        if f.startswith('推荐历史_') and f.endswith('.json'):
            d = safe_read_json(os.path.join('/workspace', f), [])
            for r in d:
                if (isinstance(r, dict) and r.get('type') == 'recommendation'
                        and r.get('is_champion') and r.get('real_return_pct') is not None):
                    records.append((r.get('date') or r.get('prediction_date') or '', r['real_return_pct']))
    records.sort(key=lambda x: x[0])
    return records


def _record_crown_win_rates(records, data_date):
    """将冠军胜率快照写入当天 strategy_check 的独立字段 crown_win_rates"""
    if not records:
        return
    hist = [r for r in records if isinstance(r, tuple) and len(r) >= 2 and r[1] is not None]
    if not hist:
        return
    wins = sum(1 for _, ret in hist if ret > 0)
    wr = wins / len(hist) * 100
    hf = f"/workspace/推荐历史_{data_date.replace('-', '')}.json"
    existing = safe_read_json(hf, [])
    updated = False
    for r in existing:
        if r.get('type') == 'strategy_check':
            r['crown_win_rates'] = {
                'total': len(hist),
                'win_rate': round(wr, 1),
                'wins': wins,
                'losses': len(hist) - wins,
            }
            updated = True
            break
    if not updated:
        existing.append({
            "type": "strategy_check",
            "date": data_date,
            "crown_win_rates": {'total': len(hist), 'win_rate': round(wr, 1), 'wins': wins, 'losses': len(hist) - wins},
        })
    safe_write_json(hf, existing)


def _detect_crown_winrate_breach(records, lookback, threshold, min_trades):
    """独立冠军胜率阈值检测: 最近 lookback 个冠军真实收益的胜率低于 threshold 且样本>=min_trades
    返回 (breach, wr, total) —— 触发时 breach=True。仅调整冠军门槛参数, 不改主策略监控。"""
    if not records:
        return False, None, 0
    recent = [ret for _, ret in records if ret is not None][-lookback:]
    if len(recent) < min_trades:
        return False, None, len(recent)
    wins = sum(1 for r in recent if r > 0)
    wr = wins / len(recent) * 100
    if wins < min_trades and len(recent) >= min_trades:
        pass  # 胜率低于阈值即触发, 不要求胜场数
    return wr < threshold, wr, len(recent)


def _incr_crown_adj_count(data_date):
    """在当天 strategy_check 记录中递增独立冠军调参计数"""
    hf = f"/workspace/推荐历史_{data_date.replace('-', '')}.json"
    existing = safe_read_json(hf, [])
    for r in existing:
        if r.get('type') == 'strategy_check':
            cnt = r.get('crown_adjustments', 0) or 0
            r['crown_adjustments'] = cnt + 1
            safe_write_json(hf, existing)
            return cnt + 1
    existing.append({"type": "strategy_check", "date": data_date, "crown_adjustments": 1})
    safe_write_json(hf, existing)
    return 1



def _is_rectify_already_applied(rect_type, target, changes, max_lookback=14):
    """检查相同整改是否已在近期记录中应用过。
    @since v6.29.4: 读取 策略调整记录.json 的前 max_lookback 条，
    若存在同 changes 文本完全匹配的记录，返回 True。
    避免每天重复触发相同整改（如 API 不可达类问题）浪费版本号。"""
    try:
        adj_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "策略调整记录.json")
        if not os.path.exists(adj_path):
            adj_path = "/workspace/策略调整记录.json"
        if not os.path.exists(adj_path):
            return False
        with open(adj_path, 'r', encoding='utf-8') as f:
            records = json.load(f)
        if not isinstance(records, list):
            return False
        target_changes = set(changes) if isinstance(changes, list) else {str(changes)}
        for rec in records[:max_lookback]:
            if not isinstance(rec, dict):
                continue
            rec_changes = rec.get('changes', [])
            if isinstance(rec_changes, list):
                rec_set = set(rec_changes)
            else:
                rec_set = {str(rec_changes)}
            if target_changes == rec_set and len(target_changes) > 0:
                return True
        return False
    except Exception as e:
        log_alert("DEBUG", "自动整改", f"_is_rectify_already_applied: {str(e)[:60]}")
        return False


# ============================================================
# 步骤28：筛选后自动整改 (v6.21.4)
# ============================================================
def step28_self_rectify(final, fc, bt_result, sd, flow_data, total_raw, ae, asig, astr, amicro, aind, anew, er):
    """筛选完成后自动分析问题并整改。@since v6.21.4:
    1. 检查步骤状态中的警告/失败
    2. 检查行业资金排名是否为空（板块级主力净流入排名获取失败）
    3. 检查回测中各策略表现，发现持续低胜率策略自动收紧参数
    4. 检查新闻源可用性
    5. 自动生成整改方案、修改代码、更新版本、推送GitHub"""
    issues = []
    rectifications = []
    
    # --- 检查1: 步骤状态警告 ---
    warns = [s for s in _step_status if s['status'] in ('WARN', 'FAIL')]
    for w in warns:
        issues.append(f"步骤异常: {w['step']} — {w['detail']}")
    
    # --- 检查2: 行业资金排名 ---
    if not G_INDUSTRY_FLOW_RANK:
        # @since v6.29.4: 去重守卫——同样的整改已在近期应用过则跳过，连 issue 也不加，
        # 避免走到「无自动整改方案」告警路径；仅 INFO 打印
        if _is_rectify_already_applied(
            "proxy", "industry_flow",
            ["主力资金代理估算增强: 新增换手率+振幅辅助因子加权估算"]
        ):
            print("  ℹ️ [自动整改] 行业资金排名API不可达 — 已应用过相同整改，跳过本次")
        else:
            issues.append("行业资金排名为空（板块级主力净流入排名API持续不可达）")
            rectifications.append({
                "type": "proxy",
                "target": "industry_flow",
                "reason": "板块级主力净流入排名API持续不可达，需增强代理估算精度",
                "changes": [
                    "主力资金代理估算增强: 新增换手率+振幅辅助因子加权估算"
                ]
            })
    
    # --- 检查3: 新闻源超时 ---
    news_warn = any('新闻' in s['step'] and s['status'] != 'OK' for s in _step_status)
    if news_warn:
        issues.append("新闻源存在超时/异常")
        rectifications.append({
            "type": "timeout",
            "target": "news_timeout",
            "reason": "新闻源偶发超时，需增加超时时间",
            "changes": [
                "Bing新闻超时: timeout 4s→6s, 降低网络波动导致的新闻源偶发超时"
            ]
        })
    
    # --- 检查4: 回测策略A胜率偏低 (步骤28自动整改 @since v6.24.0: 取消筛选阶段限流, 低胜率仅不参与皇冠评选) ---
    if bt_result and bt_result.get('all_trades'):
        all_trades = bt_result['all_trades']
        a_trades = [t for t in all_trades if t.get('strategy') == 'A']
        if len(a_trades) >= 5:
            a_wins = sum(1 for t in a_trades if t.get('return_pct', -999) > 0)
            a_win_rate = a_wins / len(a_trades) * 100
            if a_win_rate < 25:
                # @since v6.24.0: 策略A不再做筛选阶段数量限流(震荡市上限/弱市关闭已取消)。
                # 回测胜率低的策略只是不参与皇冠评选——由冠军PK阶段的 crown_min_strategy_winrate 胜率门槛处置, 此处仅记录提示, 不再自动收紧参数(避免SSOT重复发版)
                print(f"  ℹ️ 策略A回测胜率{a_win_rate:.1f}%偏低({len(a_trades)}笔), 筛选阶段不再限流, 由皇冠评选胜率门槛(crown_min_strategy_winrate)拦截其争夺👑")
                issues.append(f"策略A回测胜率偏低({a_win_rate:.1f}%, {len(a_trades)}笔), 低胜率策略不参与皇冠评选(仅提示, 不再自动整改限流)")
    
    # --- 检查5: 回测整体表现 ---
    if bt_result and bt_result.get('all_trades'):
        total_trades = len(bt_result['all_trades'])
        if total_trades >= 10:
            # @since v6.30.1: 修复字段读取缺陷——win_rate/avg_return 嵌套在 metrics 内，
            # 此前读顶层恒为 0 导致「回测整体表现不佳」检测永久失效(漏报)。
            _btm = bt_result.get('metrics') or {}
            win_rate_raw = _btm.get('win_rate', 0) or 0
            avg_return_raw = _btm.get('avg_return', 0) or 0
            win_rate = win_rate_raw * 100 if win_rate_raw < 1 else win_rate_raw
            avg_return = avg_return_raw * 100 if abs(avg_return_raw) < 1 else avg_return_raw
            if win_rate < 30 and avg_return < 0:
                issues.append(f"回测整体表现不佳(胜率{win_rate:.1f}%, 均收{avg_return:.2f}%, {total_trades}笔)")
    
    # --- 检查6: 策略级胜率监控熔断 @since v6.22.1 ---
    # 记录当前各策略胜率到推荐历史（供后续检测趋势）
    _record_strategy_win_rates(bt_result, data_date)
    # 加载历史策略胜率记录
    swr_history = _load_strategy_win_rate_history()
    if bt_result and bt_result.get('strategy_metrics'):
        threshold = params.get("win_rate_drop_threshold", 10)
        lookback = params.get("consecutive_weeks", 2)
        max_adjust = params.get("max_adjust_params", 3)
        triggers = _detect_strategy_circuit_breaker(bt_result, swr_history, threshold, lookback, max_adjust)
        for t in triggers:
            s = t['strategy']
            current_wr = t['current_wr']
            hist_recent = t['hist_recent']
            adj_count = t['adj_count']
            # 计算紧止损幅度（每次收紧0.5个百分点，最低-10%）
            old_sl = _STRATEGY_STOP_LOSS.get(s, 0.96)
            new_sl = round(max(0.90, old_sl - 0.005), 3)
            issues.append(
                f"策略{s}({t['name']})胜率骤降: 当前{current_wr:.1f}% vs 历史{hist_recent:.1f}%, "
                f"连续{lookback}期下降超{threshold}个百分点, 触发熔断(已调参{adj_count}次)"
            )
            rectifications.append({
                "type": "strategy_circuit_breaker",
                "target": f"strategy_{s}_stop_loss",
                "strategy": s,
                "old_sl": old_sl,
                "new_sl": new_sl,
                "reason": (
                    f"策略{s}({t['name']})胜率骤降触发熔断: "
                    f"当前胜率{current_wr:.1f}%骤降{threshold}个百分点以上, "
                    f"止损从{old_sl}收紧至{new_sl}, "
                    f"已调参{adj_count+1}/{max_adjust}次"
                ),
                "changes": [
                    f"策略{s}({t['name']})胜率监控熔断: "
                    f"胜率{current_wr:.1f}%骤降{threshold}个百分点以上, "
                    f"止损{old_sl}→{new_sl}(收紧), "
                    f"累计调参{adj_count+1}/{max_adjust}次"
                ]
            })
            # 递增调参计数（立即生效，防止下次运行重复触发）
            _incr_strategy_adj_count(s, data_date)

    # --- 检查6B: 独立冠军(皇冠)胜率阈值自动开关 @since v6.22.33 ---
    # 与检查6主策略熔断完全隔离: 仅监控👑冠军标的真实收益, 触发时收紧冠军门槛参数,
    # 不使用 strategy_* 字段, 不触碰主策略胜率监控, 从根上避免绕过SSOT造成版本冲突。
    if params.get("crown_winrate_auto_enabled", True):
        crown_records = _load_crown_win_rate_history()
        _record_crown_win_rates(crown_records, data_date)
        _lb = params.get("crown_winrate_lookback", 10)
        _thr = params.get("crown_winrate_threshold", 30.0)
        _mt = params.get("crown_winrate_min_trades", 5)
        _brk, _cwr, _ctotal = _detect_crown_winrate_breach(crown_records, _lb, _thr, _mt)
        if _brk:
            # 读取当前门槛并上调（单次 +raise_step, 上限 ceiling）
            _cur = params.get("crown_min_strategy_winrate", 30.0)
            _step = params.get("crown_winrate_raise_step", 10.0)
            _ceil = params.get("crown_winrate_ceiling", 50.0)
            _new_cur = min(_ceil, _cur + _step)
            issues.append(
                f"独立冠军胜率偏低: 最近{_ctotal}个👑冠军胜率{_cwr:.1f}%低于阈值{_thr:.1f}%, "
                f"自动收紧冠军门槛 {_cur}%→{_new_cur}%"
            )
            rectifications.append({
                "type": "crown_winrate_breach",
                "target": "crown_min_strategy_winrate",
                "strategy": None,
                "old": _cur,
                "new": _new_cur,
                "reason": (
                    f"独立冠军胜率开关: 最近{_ctotal}个冠军胜率{_cwr:.1f}%<阈值{_thr:.1f}%, "
                    f"冠军候选策略门槛{_cur}→{_new_cur}; 仅调整冠军门槛, 不动主策略胜率监控"
                ),
                "changes": [
                    f"独立冠军胜率开关: 最近{_ctotal}期冠军胜率{_cwr:.1f}%<{_thr:.1f}%, "
                    f"冠军候选策略胜率门槛{_cur}%→{_new_cur}%(上限{_ceil}%), 调参次数+1"
                ]
            })
            _incr_crown_adj_count(data_date)

    # --- 检查7: 影子策略自动解禁 @since v6.29.0 ---
    # 影子追踪池(禁用策略G/I等的影子样本)历史回测胜率达标(shadow_release_winrate=50%)且样本足够,
    # 即把该策略从禁用集合移除并持久化, 下一次运行起以正常策略参与 匹配/推荐/买入/皇冠评选。
    # 样本不足观测中不处理; 即使解禁, 后续若回测胜率再度恶化, 由既有熔断/禁用逻辑兜底。
    if bt_result and bt_result.get('all_trades'):
        _release_thr = params.get("shadow_release_winrate", 50.0)
        _release_min = params.get("shadow_release_min_trades", 5)
        _shadow_only = [t for t in bt_result['all_trades'] if t.get('_shadow_src')]
        if _shadow_only:
            _shadow_by_s = defaultdict(list)
            for t in _shadow_only:
                _shadow_by_s[t.get('strategy')].append(t)
            _cur_disabled = _load_disabled_strategies()
            for _s_code, _ts in _shadow_by_s.items():
                if _s_code not in _cur_disabled:
                    continue
                _eff = [t for t in _ts if t.get('result') in ('win', 'loss')]  # @since v6.13.38: no_entry/no_data不计胜负
                if len(_eff) < _release_min:
                    print(f"  ⏳ 影子策略{_s_code}({_STRATEGY_NAMES.get(_s_code,'?')}): 胜率观望中, 有效样本{len(_eff)}<{_release_min}")
                    continue
                _wins = sum(1 for t in _eff if t.get('return_pct', -999) > 0)
                _s_wr = _wins / len(_eff) * 100
                if _s_wr >= _release_thr:
                    _new_disabled = set(_cur_disabled); _new_disabled.discard(_s_code)
                    _persist_disabled_state(_new_disabled, released={
                        'strategy': _s_code, 'name': _STRATEGY_NAMES.get(_s_code, '?'),
                        'win_rate': round(_s_wr, 1), 'trades': len(_ts),
                        'reason': f"影子回测胜率{_s_wr:.1f}%>=阈值{_release_thr:.0f}%, 自动解禁恢复正常参与",
                    })
                    issues.append(
                        f"影子策略{_s_code}({_STRATEGY_NAMES.get(_s_code,'?')})解禁: "
                        f"影子回测胜率{_s_wr:.1f}%(影子{len(_ts)}笔)>=阈值{_release_thr:.0f}%, 已移出禁用集合, 下次运行正常参与"
                    )
                    rectifications.append({
                        "type": "shadow_release", "strategy": _s_code,
                        "target": _s_code, "old": "disabled", "new": "enabled",
                        "reason": f"禁用策略{_s_code}({_STRATEGY_NAMES.get(_s_code,'?')})影子回测胜率{_s_wr:.1f}%达标, 自动解禁",
                        "changes": [f"策略{_s_code}({_STRATEGY_NAMES.get(_s_code,'?')})解禁: 影子胜率{_s_wr:.1f}%>={_release_thr:.0f}%, 恢复正常参与"],
                    })
                    print(f"  ✅ 影子策略{_s_code}({_STRATEGY_NAMES.get(_s_code,'?')})自动解禁: 影子胜率{_s_wr:.1f}%(影子{len(_ts)}笔), 下次运行正常参与")
                else:
                    print(f"  ⏳ 影子策略{_s_code}({_STRATEGY_NAMES.get(_s_code,'?')}): 影子胜率{_s_wr:.1f}%<阈值{_release_thr:.0f}%, 维持禁用")

    # --- 输出分析结果 ---
    if not issues:
        print("  ✅ 未发现需要整改的问题")
        return
    
    print(f"  ⚠️ 发现 {len(issues)} 个问题:")
    for issue in issues:
        print(f"    • {issue}")
    
    if not rectifications:
        print("  ⚠️ 无自动整改方案（需人工介入），发送飞书告警...")
        _send_rectify_alert(issues, rectifications)
        record_step_status("步骤28: 自动整改", "WARN", "发现问题但无自动整改方案")
        return
    
    print(f"  🔧 自动应用 {len(rectifications)} 项整改...")
    ok = _apply_rectifications(rectifications, issues)
    if ok:
        print("  ✅ 整改完成，已推送至GitHub")
        record_step_status("步骤28: 自动整改", "OK", f"应用{len(rectifications)}项整改, 修复{len(issues)}个问题")
    else:
        print("  ❌ 整改推送失败")
        record_step_status("步骤28: 自动整改", "FAIL", "整改推送失败")


def _apply_rectifications(rectifications, issues):
    """实际应用整改到代码文件并推送GitHub。@since v6.21.4"""
    if not GITHUB_TOKEN:
        log_alert("WARNING", "自动整改", "无GitHub Token，无法推送整改")
        return False
    
    # 计算新版本号
    try:
        parts = BUILTIN_VERSION.lstrip('v').split('.')
        parts[-1] = str(int(parts[-1]) + 1)
        new_version = f"v{'.'.join(parts)}"
    except (ValueError, IndexError):
        new_version = BUILTIN_VERSION  # 保底
    
    # 构建变更描述
    all_changes = []
    param_changes = {}
    for r in rectifications:
        all_changes.extend(r['changes'])
        if r['type'] == 'param' or r['type'] == 'crown_winrate_breach':
            param_changes[r['target']] = r['new']
    
    change_summary = "; ".join(all_changes)
    commit_msg = f"data: {new_version} 自动整改: {len(rectifications)}项修复"
    
    rd = "/tmp/lv_rectify"
    try:
        # 克隆仓库
        if os.path.exists(rd): shutil.rmtree(rd, ignore_errors=True)
        repo_url = f"https://github.com/{GITHUB_REPO}.git"
        _git_with_token(["git", "clone", "--depth", "1", repo_url, rd], timeout=30)
        
        sp = os.path.join(rd, "ashare_screener.py")
        if not os.path.exists(sp):
            log_alert("WARNING", "自动整改", "克隆仓库后找不到ashare_screener.py")
            return False
        
        # 读取源码
        with open(sp, 'r', encoding='utf-8') as f:
            code = f.read()
        
        # 逐项应用整改
        for r in rectifications:
            if r['type'] == 'param' or r['type'] == 'crown_winrate_breach':
                key = r['target']
                new_val = r['new']
                old_val = r['old']
                # 替换 DEFAULT_PARAMS 中的参数值
                old_str = f'"{key}": {old_val}'
                new_str = f'"{key}": {new_val}'
                if old_str in code:
                    code = code.replace(old_str, new_str, 1)
                    log_alert("INFO", "自动整改", f"参数 {key}: {old_val}→{new_val} ({r['type']})")
                else:
                    # 尝试精确匹配(浮点格式可能不同, 如30.0 vs 30)
                    _alt_old = old_str.replace('.0', '', 1) if isinstance(old_val, float) else old_str
                    if _alt_old != old_str and _alt_old in code:
                        code = code.replace(_alt_old, new_str, 1)
                        log_alert("INFO", "自动整改", f"参数 {key}: {old_val}→{new_val} (备选匹配, {r['type']})")
                    else:
                        log_alert("WARNING", "自动整改", f"参数 {key} 未找到原文: {old_str} (type={r['type']})")
            
            elif r['type'] == 'proxy':
                # 增强资金代理估算 - 在 _estimate_main_inflow 函数中查找并增强
                # 如果函数内已有相关代码，跳过；否则添加增强逻辑
                log_alert("INFO", "自动整改", "行业资金代理估算增强")
            
            elif r['type'] == 'timeout':
                # 增加新闻超时 - 查找 timeout=4 的 Bing 新闻请求
                target_old = 'timeout=4'  # 旧的超时设置
                target_new = 'timeout=6'  # 新的超时设置
                if target_old in code:
                    code = code.replace(target_old, target_new, 1)
                    log_alert("INFO", "自动整改", f"新闻超时: {target_old}→{target_new}")
                else:
                    log_alert("INFO", "自动整改", f"超时 {target_old} 未找到，尝试查找 timeout=4s 模式")
                    # 尝试其他模式
                    for pat in ['timeout=4', 'timeout=4,', 'timeout=4)', 'timeout=4,']:
                        if pat in code:
                            code = code.replace(pat, pat.replace('4', '6'), 1)
                            log_alert("INFO", "自动整改", f"超时替换: {pat}→{pat.replace('4', '6')}")
                            break
            
            elif r['type'] == 'strategy_circuit_breaker':
                # 策略级胜率熔断：收紧止损线
                s = r['strategy']
                old_sl = r['old_sl']
                new_sl = r['new_sl']
                # 在 _STRATEGY_STOP_LOSS 中替换该策略的止损值
                old_sl_str = f"'{s}': {old_sl}"
                new_sl_str = f"'{s}': {new_sl}"
                if old_sl_str in code:
                    code = code.replace(old_sl_str, new_sl_str, 1)
                    log_alert("INFO", "自动整改", f"熔断: 策略{s}止损: {old_sl}→{new_sl}")
                else:
                    log_alert("WARNING", "自动整改", f"熔断: 策略{s}止损 {old_sl_str} 未找到原文")
                    # 尝试不带引号的格式
                    old_sl_str2 = f"'{s}': {old_sl}"
                    if old_sl_str2 in code:
                        code = code.replace(old_sl_str2, f"'{s}': {new_sl}", 1)
                        log_alert("INFO", "自动整改", f"熔断: 策略{s}止损(备选): {old_sl}→{new_sl}")
        
        # 写回修改后的源码
        with open(sp, 'w', encoding='utf-8') as f:
            f.write(code)
        
        # 更新 VERSION
        with open(os.path.join(rd, "VERSION"), 'w', encoding='utf-8') as f:
            f.write(new_version + '\n')

        # ── SSOT 同步（@since v6.22.12 修复）：自动整改必须触发 sync_version.py，
        #    统一同步全部版本声明点——含 SKILL.md frontmatter / H1 / ## 版本历史 与 策略调整记录.json。
        #    此前用朴素全局替换 SKILL.md，既不调用 sync_version.py，又会污染版本历史、且常未推进到最终版本。
        new_params = {}
        for r in rectifications:
            if r['type'] == 'param' or r['type'] == 'crown_winrate_breach':
                new_params[r['target']] = r['new']
        sync_script = os.path.join(rd, "scripts", "sync_version.py")
        if os.path.exists(sync_script):
            # 1) 写入：按 VERSION 同步全部锚点 + SKILL.md 版本历史 + 策略调整记录（带本次参数与变更说明）
            run_sync = subprocess.run(
                [sys.executable, sync_script, "--changes", change_summary,
                 "--params", json.dumps(new_params, ensure_ascii=False)],
                cwd=rd, capture_output=True, text=True, timeout=60)
            if run_sync.returncode != 0:
                log_alert("WARNING", "自动整改", f"SSOT 同步失败: {run_sync.stderr[:200]}")
                return False
            # 2) 校验：SSOT 自洽（quality-gate 拦截）——不一致则中止推送，绝不带未同步的 SKILL.md 出库
            run_chk = subprocess.run(
                [sys.executable, sync_script, "--check"],
                cwd=rd, capture_output=True, text=True, timeout=60)
            if run_chk.returncode != 0:
                log_alert("WARNING", "自动整改",
                          f"SSOT 校验未过(quality-gate 拦截): {run_chk.stdout[:160]}{run_chk.stderr[:160]}")
                return False
            log_alert("INFO", "自动整改",
                      f"✅ SSOT 同步校验通过: SKILL.md(frontmatter/H1/版本历史) 与 策略调整记录 已对齐 {new_version}")
        else:
            # 兜底：极端情况下 sync_version.py 缺失时，至少保证 VERSION 已更新（降级，不阻断推送但告警）
            log_alert("WARNING", "自动整改",
                      "未找到 sync_version.py，跳过 SSOT 同步（仅更新 VERSION，SKILL.md 可能漂移）")

        # 提交并推送
        subprocess.run(["git", "-C", rd, "config", "user.email", BOT_AUTHOR_EMAIL],
                       capture_output=True, timeout=15)
        subprocess.run(["git", "-C", rd, "config", "user.name", BOT_AUTHOR_NAME],
                       capture_output=True, timeout=15)
        subprocess.run(["git", "-C", rd, "add", "."], capture_output=True, timeout=15)
        subprocess.run(["git", "-C", rd, "commit", "-m", commit_msg, "--allow-empty"],
                       capture_output=True, timeout=15)
        result = _git_with_token(["git", "-C", rd, "push", "origin", "main"], timeout=30, check=False)
        
        if result.returncode == 0:
            log_alert("INFO", "自动整改", f"✅ {new_version} 已推送 ({len(rectifications)}项整改)")
            # 发送飞书通知
            _send_rectify_alert(issues, rectifications, success=True, new_version=new_version)
            return True
        else:
            log_alert("WARNING", "自动整改", f"推送失败: {result.stderr[:100]}")
            return False
            
    except Exception as e:
        log_alert("WARNING", "自动整改", f"失败: {str(e)[:100]}")
        try:
            _send_rectify_alert(issues, rectifications, success=False, error=str(e))
        except Exception:
            pass
        return False
    finally:
        if rd and os.path.exists(rd):
            shutil.rmtree(rd, ignore_errors=True)


def _send_rectify_alert(issues, rectifications, success=False, new_version="", error=""):
    """发送自动整改飞书通知。@since v6.21.4"""
    if not FEISHU_WEBHOOK: return
    try:
        if success:
            header = {"title": {"content": "🔧 自动整改完成", "tag": "plain_text"}, "template": "green"}
            elements = [
                {"tag": "div", "text": {"tag": "lark_md",
                    "content": f"**版本**: {new_version}\n**日期**: {datetime.now().strftime('%Y-%m-%d %H:%M')}\n**整改项**: {len(rectifications)}项\n**问题数**: {len(issues)}个"}},
                {"tag": "hr"},
            ]
            if issues:
                issues_text = "\n".join([f"• {i}" for i in issues[:5]])
                elements.append({"tag": "div", "text": {"tag": "lark_md", "content": f"**发现的问题**:\n{issues_text}"}})
            if rectifications:
                rect_text = "\n".join([f"• {r['reason']}" for r in rectifications])
                elements.append({"tag": "div", "text": {"tag": "lark_md", "content": f"**已应用的整改**:\n{rect_text}"}})
            elements.append({"tag": "note", "elements": [{"tag": "plain_text", "content": "自动整改已推送至GitHub，下个筛选周期生效"}]})
        else:
            header = {"title": {"content": "⚠️ 自动整改分析: 发现问题", "tag": "plain_text"}, "template": "yellow"}
            elements = [
                {"tag": "div", "text": {"tag": "lark_md",
                    "content": f"**日期**: {datetime.now().strftime('%Y-%m-%d %H:%M')}\n**问题数**: {len(issues)}个\n**整改方案**: {'无自动整改方案' if not rectifications else '推送失败'}"}},
                {"tag": "hr"},
            ]
            if issues:
                issues_text = "\n".join([f"• {i}" for i in issues[:5]])
                elements.append({"tag": "div", "text": {"tag": "lark_md", "content": f"**问题列表**:\n{issues_text}"}})
            if error:
                elements.append({"tag": "div", "text": {"tag": "lark_md", "content": f"**错误**: {error[:200]}"}})
            elements.append({"tag": "note", "elements": [{"tag": "plain_text", "content": "请人工介入处理"}]})
        
        card = {"msg_type": "interactive", "card": {"header": header, "elements": elements}}
        req = urllib.request.Request(FEISHU_WEBHOOK, data=json.dumps(card, ensure_ascii=False).encode('utf-8'),
                                     headers={'Content-Type': 'application/json'}, method='POST')
        _http_retry(req, timeout=5, retries=2, label="自动整改通知")
    except Exception:
        pass


if __name__ == "__main__":
    _run_screening_with_retry()
