# ============================================================
# A股短线筛选 — 历史回测模块 v6.33.10
# 读取推荐历史，获取后续K线，模拟止盈止损，计算回测指标
# 新增: HTML报告生成、飞书推送、回测标记查找
# @since v6.16.14: 回测交易明细按日期均匀采样——替代简单top20/30，确保多日数据均可见；综合指标新增样本日期范围
# @since v6.22.8: 皇冠回测补全冠军标的完整历史(突破28天窗口) + 主交易明细表强制包含冠军交易
# @since v6.13.38: no_entry改为独立结果类型——限价单未成交不计入loss，独立标记⚪，显示理论收益但不计入胜率统计
# @since v6.13.30: no_entry直接标记失败——限价单未成交视为策略失效，计入loss不再排除
# @since v6.13.24: _try_tencent增加Referer头(修复无数据) + 解析过滤非列表元素 + 超时10s + max_drawdown改用复合收益率
# @since v6.13.23: _fetch_kline_range 增加重试(2次)、三级兜底(宽泛日期)、run_backtest 增加跨日期K线复用
# ============================================================

import urllib.request
import urllib.error
import json
import ssl
import html
import time
import os
from collections import defaultdict, Counter
from datetime import datetime, timedelta


def _load_version():
    """SSOT: 从仓库根 VERSION 文件读取，消除页脚硬编码漂移。
    兜底：VERSION 缺失时回退内嵌版本，保证模块可独立运行。"""
    _HERE = os.path.dirname(os.path.abspath(__file__))
    for _p in (
        os.path.join(_HERE, "..", "VERSION"),  # 模块在 lib/ 子目录
        os.path.join(_HERE, "VERSION"),          # 模块在仓库根
        os.path.join(os.getcwd(), "VERSION"),    # 当前工作目录
    ):
        try:
            with open(_p, "r", encoding="utf-8") as _f:
                _v = _f.read().strip()
                if _v:
                    return _v
        except OSError:
            continue
    return "v6.33.10"  # 兜底版本（由 sync_version.py 锚定同步）


BUILTIN_VERSION = _load_version()

# @since v6.12.24: 独立SSL上下文，解除对主脚本全局opener的依赖
_BT_SSL_CTX = ssl._create_unverified_context()

# 策略止损/止盈比例（与主脚本 _STRATEGY_STOP_LOSS / _STRATEGY_TAKE_PROFIT 一致）@since v6.13.10: 同步主脚本
# @since v6.25.0: 止损全线收窄至3.5%-4%（与主脚本同源同步）。归因量化：止损宽≤4%胜率50% vs >4%仅30%
_STRATEGY_STOP_LOSS = {
    'A': 0.96, 'B': 0.965, 'C': 0.972, 'D': 0.965, 'E': 0.968,  # @since v6.30.0: C/E止损同步收紧(C→2.8%,E→3.2%)
    'F': 0.96, 'G': 0.962, 'H': 0.962, 'I': 0.96, 'J': 0.96,
    'K': 0.96, 'L': 0.96, 'M': 0.965, 'N': 0.96, 'O': 0.96,
    'P': 0.96, 'Q': 0.96, 'R': 0.96, 'S': 0.96, 'T': 0.96,
    'U': 0.96,
    # @since v6.27.0: 新增V/W/X
    'V': 0.962, 'W': 0.96, 'X': 0.962,
}
# @since v6.25.0: 行业负面清单——回测胜率<40%的弱势行业，回测模拟时跳过其历史推荐，保持一致。
# 与主脚本 ashare_screener.py 的 _WEAK_INDUSTRIES 同步。
_WEAK_INDUSTRIES = frozenset({'传媒', '商贸零售', '基础化工', '有色金属', '机械设备', '汽车', '非银金融', '食品饮料', '医药生物', '计算机', '环保', '交通运输'})
_STRATEGY_TAKE_PROFIT = {
    'A': 1.05, 'B': 1.07, 'C': 1.05, 'D': 1.05, 'E': 1.04,
    'F': 1.04, 'G': 1.05, 'H': 1.06, 'I': 1.05, 'J': 1.06,
    'K': 1.05, 'L': 1.06, 'M': 1.05, 'N': 1.05, 'O': 1.05,
    'P': 1.05, 'Q': 1.05, 'R': 1.05, 'S': 1.04, 'T': 1.04,
    'U': 1.06,  # @since P0-1: 补齐U(涨停追击)，与主脚本 _STRATEGY_TAKE_PROFIT['U'] 一致
    # @since v6.27.0: 新增V/W/X
    'V': 1.06, 'W': 1.05, 'X': 1.06,
}
_STRATEGY_NAMES = {
    'A': '动量延续', 'B': '超跌反弹', 'C': '事件驱动', 'D': '回调企稳',
    'E': '资金埋伏', 'F': '主力资金', 'G': '横盘突破', 'H': '地量见底',
    'I': '均线突破', 'J': '龙回头', 'K': '缺口回补', 'L': '黄金坑',
    'M': '涨停回调', 'N': '新高突破', 'O': '回踩均线', 'P': '地量反弹',
    'Q': 'W底突破', 'R': '主力共振(强)', 'S': '主力共振(弱)', 'T': '主力观察',
    'U': '涨停追击',
    # @since v6.27.0: 新增V/W/X
    'V': '业绩预告跳空', 'W': '龙虎榜承接', 'X': '板块共振跟随',
}

DATA_DIR = os.environ.get('LV_DATA_DIR', '/workspace')


def _safe_read_json(path, default=None):
    try:
        if not os.path.exists(path):
            return default if default is not None else []
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except (json.JSONDecodeError, FileNotFoundError, OSError):
        return default if default is not None else []


def _try_sina(code, req_lmt):
    """@since v6.33.1: 新浪日K备用源——腾讯瞬时故障时的第二HTTP数据源，打破腾讯单点依赖。
    新浪 JSONP 返回含前缀，需剥离后解析。验证(2026-10-21): https://quotes.sina.cn 沙箱可用，字段 day/open/high/low/close/volume。"""
    try:
        mc = 'sh' if code.startswith('6') else 'sz'
        url = (f'https://quotes.sina.cn/cn/api/jsonp.php/var%20_cn_{mc}{code}='
               f'/CN_MarketDataService.getKLineData?symbol={mc}{code}&scale=240&ma=no&datalen={req_lmt}')
        req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
        with urllib.request.urlopen(req, timeout=10, context=_BT_SSL_CTX) as resp:
            body = resp.read().decode(errors='ignore')
        # 剥离 JSONP 包装: 前缀到 '([' , 后缀到 ')]' 之后
        start = body.find('([')
        end = body.rfind(')')
        if start < 0 or end <= start + 1:
            return None
        arr = json.loads(body[start + 1:end])
        result = []
        for d in arr:
            if isinstance(d, dict):
                result.append({
                    'date': str(d.get('day', '')),
                    'open': float(d.get('open', 0)),
                    'close': float(d.get('close', 0)),
                    'high': float(d.get('high', 0)),
                    'low': float(d.get('low', 0)),
                    'volume': float(d.get('volume', 0)),
                })
        result.sort(key=lambda x: x['date'])
        return result if result else None
    except Exception:
        return None


def _fetch_kline_range(code, start_date, lmt=15):
    """v6.33.1: 获取指定日期之后N根日K线（腾讯HTTP重试 → 新浪HTTP备源 → iTick降级 → 宽泛兜底）
    沙箱内东方财富API被阻断，切换为腾讯HTTP作为一级数据源；@since v6.33.1 新增新浪日K二级HTTP备源，
    打破腾讯单点依赖——此前腾讯瞬时故障时全量 no_data 静默降级，回测指标恒0且无告警。"""

    def _parse_tencent_days(data, mc, code):
        """解析腾讯HTTP返回的日K线数据，过滤非列表元素（如分红信息字典）"""
        days = (data.get('data', {}).get(f'{mc}{code}', {}).get('qfqday', None) or
                data.get('data', {}).get(f'{mc}{code}', {}).get('day', []))
        if not days:
            return None
        result = []
        for d in days:
            if isinstance(d, list) and len(d) >= 6:
                result.append({
                    'date': d[0], 'open': float(d[1]),
                    'close': float(d[2]), 'high': float(d[3]),
                    'low': float(d[4]), 'volume': float(d[5]),
                })
        return result if result else None

    def _try_tencent(req_lmt):
        """尝试腾讯HTTP请求，返回K线列表或None"""
        mc = 'sh' if code.startswith('6') else 'sz'
        url = (f'https://proxy.finance.qq.com/ifzqgtimg/appstock/app/fqkline/get?'
               f'param={mc}{code},day,,,{req_lmt},qfq')
        # @since v6.13.24: 增加Referer头，修复无数据问题（腾讯API检查Referer）
        req = urllib.request.Request(url, headers={
            'User-Agent': 'Mozilla/5.0',
            'Referer': 'https://gu.qq.com/'})
        with urllib.request.urlopen(req, timeout=10, context=_BT_SSL_CTX) as resp:
            data = json.loads(resp.read().decode())
        return _parse_tencent_days(data, mc, code)

    # @since v6.13.23: 一级数据源 — 腾讯HTTP，最多2次重试
    for attempt in range(2):
        try:
            raw = _try_tencent(lmt + 15)
            if raw:
                result = [r for r in raw if r['date'] >= start_date]
                if not result:
                    # 回退：取最新K线作为参考
                    result = raw[-1:]
                if result:
                    return result
            # days为空：等1秒后重试
            if attempt == 0:
                time.sleep(1)
        except Exception as e:
            if os.environ.get('LV_DEBUG'):
                print(f"  [回测K线] 腾讯HTTP失败 {code} (attempt {attempt+1}): {str(e)[:60]}")
            if attempt == 0:
                time.sleep(1)

    # @since v6.33.1: 二级HTTP备源 — 新浪日K（打破腾讯单点依赖；腾讯瞬时故障时兜底）
    sina_raw = _try_sina(code, lmt + 15)
    if sina_raw:
        result = [r for r in sina_raw if r['date'] >= start_date]
        if not result:
            result = sina_raw[-1:]
        if result:
            if os.environ.get('LV_DEBUG'):
                print(f"  [回测K线] 腾讯失败→新浪备源 {code} 取到{len(result)}根")
            return result

    # 三级降级: iTick API
    itick_key = os.environ.get("ITICK_API_KEY", "")
    if itick_key:
        try:
            region = 'SH' if code.startswith('6') else 'SZ'
            url = f'https://api.itick.org/stock/kline?region={region}&code={code}&kType=8&limit={lmt + 10}'
            req = urllib.request.Request(url, headers={
                'User-Agent': 'Mozilla/5.0',
                'accept': 'application/json',
                'token': itick_key})
            with urllib.request.urlopen(req, timeout=10, context=_BT_SSL_CTX) as resp:
                data = json.loads(resp.read().decode())
            bars = data.get('data', [])
            if bars:
                bars_all = sorted([{
                    'date': datetime.fromtimestamp(b['t'] / 1000).strftime('%Y-%m-%d'),
                    'open': b['o'], 'close': b['c'], 'high': b['h'],
                    'low': b['l'], 'volume': b['v'],
                } for b in bars], key=lambda x: x['date'])
                result = [r for r in bars_all if r['date'] >= start_date]
                if result:
                    return result
                # @since v6.13.23: iTick有数据但全在start_date之前，取最新一根
                if bars_all:
                    return bars_all[-1:]
        except Exception as e:
            if os.environ.get('LV_DEBUG'):
                print(f"  [回测K线] iTick失败 {code}: {str(e)[:60]}")

    # @since v6.13.23: 三级兜底 — 更宽日期范围请求腾讯HTTP（lmt=30），不限制start_date
    try:
        raw = _try_tencent(30)
        if raw:
            raw.sort(key=lambda x: x['date'])
            return raw[-min(len(raw), lmt):]
    except Exception as e:
        if os.environ.get('LV_DEBUG'):
            print(f"  [回测K线] 腾讯HTTP兜底失败 {code}: {str(e)[:60]}")

    return []


def _simulate_trade(entry, stop_loss, take_profit, klines, hold_days=10):
    """模拟单笔交易：盘中触及止损/止盈则出场，否则持有到期
    @since v6.13.14: 新增移动止损(盈利达TP50%时保本) + 时间止损(持仓3天仍亏损则离场)
    @since v6.22.15: 限价单未成交直接标注no_entry，不再次日开盘追入；no_entry不计入胜负，独立统计"""
    if not klines:
        return {'result': 'no_data', 'exit_price': entry, 'exit_date': '',
                'exit_reason': 'no_data', 'return_pct': 0, 'hold_days': 0,
                'max_drawdown_pct': 0, 'max_profit_pct': 0}

    max_floating_loss = 0.0  # @since v6.16.27: 重命名，更准确反映单笔最大浮亏
    max_profit = 0.0
    kl = klines[:hold_days]

    # @since v6.22.15: 限价单未成交直接标注no_entry——次日最低价>进场价说明限价挂单无法成交
    # 不再以次日开盘价追入，未成交交易独立统计，不计入胜率
    if kl[0]['low'] > entry:
        return {'result': 'no_entry', 'exit_price': round(entry, 2), 'exit_date': kl[0]['date'],
                'exit_reason': 'limit_not_filled', 'return_pct': 0, 'hold_days': 0,
                'max_drawdown_pct': 0, 'max_profit_pct': 0}

    return _simulate_single(entry, stop_loss, take_profit, kl, hold_days, max_floating_loss, max_profit)


def _simulate_single(entry, stop_loss, take_profit, kl, hold_days=10, max_floating_loss=0.0, max_profit=0.0):
    """核心模拟循环：不含追入逻辑，供_simulate_trade追入后调用"""
    # @since v6.13.14: 移动止损 — 盈利达止盈目标50%时，将止损上移至保本价
    trailing_active = False
    trailing_stop = entry  # 保本价

    for i, k in enumerate(kl):
        high_pct = (k['high'] - entry) / entry * 100
        low_pct = (k['low'] - entry) / entry * 100
        max_profit = max(max_profit, high_pct)
        max_floating_loss = min(max_floating_loss, low_pct)

        # @since v6.12.12: A股T+1规则 — 当日买入不可卖出，i=0跳过止盈止损检查
        if i == 0:
            continue

        # @since v6.13.14: 移动止损激活 — 当日最高价达到止盈目标的50%
        if not trailing_active:
            tp_mid = (entry + take_profit) / 2
            if k['high'] >= tp_mid:
                trailing_active = True

        # @since v6.13.14: 时间止损 — 持仓第3天收盘仍亏损则离场
        if i >= 3:
            if k['close'] < entry:
                return {
                    'result': 'loss', 'exit_price': round(k['close'], 2),
                    'exit_date': k['date'], 'exit_reason': 'time_stop',
                    'return_pct': round((k['close'] - entry) / entry * 100, 2),
                    'hold_days': i + 1,
                    'max_drawdown_pct': round(max_floating_loss, 2),
                    'max_profit_pct': round(max_profit, 2),
                }

        # 出场优先级: 止盈 > 移动止损 > 固定止损
        if k['high'] >= take_profit:
            return {
                'result': 'win', 'exit_price': take_profit,
                'exit_date': k['date'], 'exit_reason': 'take_profit',
                'return_pct': round((take_profit - entry) / entry * 100, 2),
                'hold_days': i + 1,
                'max_drawdown_pct': round(max_floating_loss, 2),
                'max_profit_pct': round(max_profit, 2),
            }

        # 移动止损: 激活后若跌破保本价则离场
        # @since P0-1: 修复"虚假胜利"——旧实现硬编码 return_pct=0.0 却标记 result='win'，
        # 把不赚不亏的保本出场计入胜率分子，系统性高估胜率。
        # 改为按实际出场价(trailing_stop)算真实收益，result 由 return_pct 派生。
        if trailing_active and k['low'] <= trailing_stop:
            ts_return_pct = round((trailing_stop - entry) / entry * 100, 2)
            return {
                'result': 'win' if ts_return_pct > 0 else 'loss',
                'exit_price': trailing_stop,
                'exit_date': k['date'], 'exit_reason': 'trailing_stop',
                'return_pct': ts_return_pct, 'hold_days': i + 1,
                'max_drawdown_pct': round(max_floating_loss, 2),
                'max_profit_pct': round(max_profit, 2),
            }

        if k['low'] <= stop_loss:
            return {
                'result': 'loss', 'exit_price': stop_loss,
                'exit_date': k['date'], 'exit_reason': 'stop_loss',
                'return_pct': round((stop_loss - entry) / entry * 100, 2),
                'hold_days': i + 1,
                'max_drawdown_pct': round(max_floating_loss, 2),
                'max_profit_pct': round(max_profit, 2),
            }

    last_k = kl[-1]
    ret_pct = (last_k['close'] - entry) / entry * 100
    return {
        'result': 'win' if ret_pct > 0 else 'loss',
        'exit_price': round(last_k['close'], 2),
        'exit_date': last_k['date'],
        'exit_reason': 'hold_expire',
        'return_pct': round(ret_pct, 2),
        'hold_days': len(kl),
        'max_drawdown_pct': round(max_floating_loss, 2),
        'max_profit_pct': round(max_profit, 2),
    }


def _compute_metrics(trades):
    """计算回测指标
    @since v6.22.15: no_entry独立统计，不计入有效样本（限价未成交），胜率/均收/盈亏比/夏普均排除no_entry"""
    if not trades:
        return {'total': 0, 'win_rate': 0, 'avg_return': 0,
                'max_drawdown': 0, 'profit_factor': 0, 'sharpe': 0}

    total = len(trades)
    # @since P0-1: 胜率口径改为"真实收益为正"，不再信任 result 标签。
    # 旧口径 result=='win' 会把 return_pct=0 的保本出场计为胜；现 result 已由 return_pct 派生
    # (见 _simulate_single)，此处直接以收益判定，双保险防止历史/外部数据带入错误标签。
    # no_data/holding 样本 return_pct 恒为 0，不会被误计为胜。
    wins = [t for t in trades if t.get('return_pct', 0) > 0]
    losses = [t for t in trades if t['result'] == 'loss']
    no_data = [t for t in trades if t['result'] == 'no_data']
    # @since v6.22.15: no_entry独立统计，不计入有效样本（限价未成交）
    no_entry = [t for t in trades if t['result'] == 'no_entry']
    no_entry_count = len(no_entry)
    valid_count = total - len(no_data) - no_entry_count  # @since v6.22.15: no_entry排除出有效样本

    win_rate = len(wins) / max(valid_count, 1) * 100 if valid_count > 0 else 0
    avg_return = sum(t['return_pct'] for t in trades if t['result'] not in ('no_data', 'no_entry')) / max(valid_count, 1) if valid_count > 0 else 0  # @since v6.22.15: no_entry排除
    avg_win = sum(t['return_pct'] for t in wins) / len(wins) if wins else 0
    avg_loss = sum(t['return_pct'] for t in losses) / len(losses) if losses else 0
    avg_hold = sum(t['hold_days'] for t in trades if t['hold_days'] > 0 and t['result'] != 'no_entry') / max(valid_count, 1)  # @since v6.22.15: no_entry排除

    # @since v6.22.15: 盈亏比改为总额比（总盈利/总亏损绝对值），排除no_data和no_entry
    total_win_amt = sum(t['return_pct'] for t in wins) if wins else 0
    total_loss_amt = abs(sum(t['return_pct'] for t in losses)) if losses else 0
    profit_factor = round(total_win_amt / total_loss_amt, 2) if total_loss_amt > 0 else 0

    # @since v6.22.15: 最大回撤改用复合收益率计算，排除no_data和no_entry
    max_dd = 0.0; cum_val = 1.0; peak_val = 1.0
    for t in trades:
        if t['result'] in ('no_data', 'no_entry'):  # @since v6.22.15: no_entry排除
            continue
        cum_val *= (1 + t['return_pct'] / 100.0)
        peak_val = max(peak_val, cum_val)
        dd = (peak_val - cum_val) / peak_val * 100.0
        max_dd = max(max_dd, dd)

    returns = [t['return_pct'] for t in trades if t['result'] not in ('no_data', 'no_entry')]  # @since v6.22.15: no_entry排除
    if len(returns) > 1:
        avg_r = sum(returns) / len(returns)
        variance = sum((r - avg_r) ** 2 for r in returns) / (len(returns) - 1)
        std = variance ** 0.5
        sharpe = avg_r / std if std > 0 else 0
    else:
        sharpe = 0

    return {
        'total': total, 'wins': len(wins), 'losses': len(losses),
        'no_data': len(no_data), 'no_entry': no_entry_count,
        'win_rate': round(win_rate, 1),
        'avg_return': round(avg_return, 2), 'avg_win': round(avg_win, 2),
        'avg_loss': round(avg_loss, 2), 'avg_hold_days': round(avg_hold, 1),
        'profit_factor': round(profit_factor, 2),
        'max_drawdown': round(max_dd, 2), 'sharpe': round(sharpe, 2),
    }


def run_backtest(hold_days=10, max_days_lookback=90):
    """运行历史回测"""
    print("\n[步骤25] 历史回测...")

    history = []
    shadow_record = 0
    # @since v6.28.0: 影子追踪——禁用策略(G/I等)匹配标的承载于 影子追踪_*.json, 一并纳入回测
    #   重算禁用策略胜率(供解禁评估); 用 _shadow_src 标记来源便于报告区分
    _src_prefix = ('推荐历史_', '影子追踪_')
    for _any_f in os.listdir(DATA_DIR):
        if not (_any_f.startswith('推荐历史_') or _any_f.startswith('影子追踪_')) or not _any_f.endswith('.json'):
            continue
        _records = _safe_read_json(os.path.join(DATA_DIR, _any_f))
        for r in _records:
            _t = r.get('type')
            if _t == 'recommendation':
                r['_shadow_src'] = False
                history.append(r)
            elif _t == 'shadow':
                r['_shadow_src'] = True
                r['type'] = 'recommendation'  # 复用下游撮合/统计口径, 重算其未来收益
                history.append(r)
                shadow_record += 1
    if shadow_record and not any(x.get('_shadow_src') for x in history):
        print(f"  影子追踪: 纳入 {shadow_record} 条禁用策略样本")
    elif shadow_record:
        print(f"  影子追踪: 纳入 {shadow_record} 条禁用策略(G/I)样本")
    else:
        print("  影子追踪: 本期无禁用策略样本")

    if not history:
        print("  无推荐历史记录，跳过回测")
        return {'all_trades': [], 'metrics': {}, 'strategy_metrics': {}, 'industry_metrics': {}}

    today = datetime.now() + timedelta(hours=8)  # @since v6.13.10: 北京时间（与主脚本一致）
    today_str = today.strftime('%Y-%m-%d')
    # @since v6.20.12 修复：回测"缺失昨日数据"
    # 根因：旧逻辑完全以 prediction_date(买入日) 做包含过滤与分组。盘后运行的推荐会被打上
    #   prediction_date=下一交易日(如 08-06 盘后→08-07)，当回测在买入日(08-07)当天运行时，
    #   prediction_date<today 不成立 → 整批被排除，08-06 的推荐从报告中消失。
    #   即便后续出现，也被归到 08-07(prediction_date) 而非 08-06(实际运行日)，用户找不到"昨日"数据。
    # 修复：
    #   1) 包含/窗口过滤改用记录的真实运行日 date(=data_date)；过去任一天产生的推荐都应被呈现；
    #   2) K线获取起点仍用 prediction_date(买入日)，保证从实际买入日开盘回放；
    #   3) 买入日尚未收盘(prediction_date>=today)的推荐标记 holding/no_data，仅展示、不计入胜率，
    #      待买入日收盘后自动转为有效样本；报表分组/日期列改用 date(运行日)，使"昨日"可定位。
    # @since v6.22.14: 皇冠回测——收集所有历史冠军标的(非仅最新一只),
    #   每只冠军标的都补全完整历史交易记录，展示全部冠军标的的回测表现
    #   在完整 history(尚未按 today 过滤) 中收集所有 is_champion 且 prediction_date < today 的记录
    all_champion_codes = set()
    latest_champion_code = None
    latest_champion_date = None
    for h in history:
        if h.get('is_champion') and h.get('prediction_date') and h.get('prediction_date') < today_str:
            code = h.get('code')
            if code:
                all_champion_codes.add(code)
                pd = h.get('prediction_date')
                if latest_champion_date is None or pd > latest_champion_date:
                    latest_champion_date = pd
                    latest_champion_code = code
    current_champion_code = latest_champion_code  # 保留兼容，最新冠军用于 trade['is_champion'] 标记
    # @since v6.22.8: 保存完整历史，用于后续补全冠军标的全部历史交易记录
    _full_history = list(history)
    cutoff = today - timedelta(days=max_days_lookback)
    # @since v6.20.12: 包含过滤改用运行日 date(而非买入日 prediction_date)，修复盘后推荐被整体排除；
    #   同日新生成的推荐(运行日==today)仍排除——尚无完整运行日数据；冠军记录豁免该排除。
    # @since v6.20.16: 运行日优先取 run_date(实际运行日历日)，无则回退 date(=data_date)
    _rdate = lambda h: h.get('run_date') or h.get('date') or ''
    history = [h for h in history
               if _rdate(h) and _rdate(h) >= cutoff.strftime('%Y-%m-%d')
               and (_rdate(h) < today.strftime('%Y-%m-%d') or h.get('is_champion'))]
    # @since v6.22.14: 所有冠军标的完整历史——将全部冠军标的的所有历史记录纳入回测，
    #   确保皇冠回测交易明细不受28天窗口限制，展示所有冠军标的完整交易记录
    _existing_keys = set()
    for h in history:
        _key = (h.get('code'), (h.get('run_date') or h.get('date')), h.get('strategy'), round(h.get('entry') or 0, 2))
        _existing_keys.add(_key)
    _total_added = 0
    for champ_code in all_champion_codes:
        _champion_records = [h for h in _full_history if h.get('code') == champ_code]
        _added = 0
        for h in _champion_records:
            _key = (h.get('code'), (h.get('run_date') or h.get('date')), h.get('strategy'), round(h.get('entry') or 0, 2))
            if _key not in _existing_keys:
                history.append(h)
                _existing_keys.add(_key)
                _added += 1
        if _added > 0:
            _total_added += _added
            print(f"  皇冠回测: 补全冠军标的 {champ_code} 历史 {_added} 条记录(超出28天窗口)")
    if _total_added > 0:
        print(f"  皇冠回测: 共{len(all_champion_codes)}只冠军标的, 补全{_total_added}条记录")

    # @since v6.13.10: 去重key改为(code,date,strategy,entry)，保留同股票不同策略的推荐
    # @since v6.20.12: 去重key改用运行日 date(与包含过滤一致)，避免盘后推荐(prediction_date=次日)被误并
    seen = set()
    unique_history = []
    for h in history:
        key = (h.get('code'), (h.get('run_date') or h.get('date')), h.get('strategy'), round(h.get('entry') or 0, 2))
        if key not in seen:
            seen.add(key)
            unique_history.append(h)
    history = unique_history

    print(f"  推荐历史: {len(history)} 条")

    code_kline_cache = {}
    # @since v6.13.23: 按code聚合所有pred_date，先尝试精确获取，失败后启用跨日期复用
    codes_to_fetch = set((h.get('code', ''), h.get('prediction_date', '')) for h in history)
    print(f"  获取后续K线: {len(codes_to_fetch)} 个(代码,日期)组合...")

    # @since v6.13.23: 同code的K线缓存（按日期），用于跨日期复用兜底
    code_all_klines = {}

    for code, pred_date in codes_to_fetch:
        if not code or not pred_date:
            continue
        cache_key = (code, pred_date)
        if cache_key in code_kline_cache:
            continue
        klines = _fetch_kline_range(code, pred_date, lmt=hold_days + 5)
        if klines:
            code_kline_cache[cache_key] = {k['date']: k for k in klines}
            # @since v6.13.23: 聚合到code_all_klines用于跨日期复用
            if code not in code_all_klines:
                code_all_klines[code] = {}
            code_all_klines[code].update({k['date']: k for k in klines})
        time.sleep(0.02)

    # @since v6.13.23: 对于获取失败的(code, pred_date)，尝试从同code其他日期缓存中复用
    missing_count = 0
    reused_count = 0
    for code, pred_date in codes_to_fetch:
        cache_key = (code, pred_date)
        if cache_key in code_kline_cache:
            continue
        if code in code_all_klines and code_all_klines[code]:
            # 找到pred_date之后最近的K线
            all_dates = sorted(code_all_klines[code].keys())
            post_dates = [d for d in all_dates if d >= pred_date]
            if post_dates:
                code_kline_cache[cache_key] = {d: code_all_klines[code][d] for d in post_dates[:hold_days + 5]}
                reused_count += 1
            else:
                missing_count += 1
        else:
            missing_count += 1

    if reused_count > 0:
        print(f"  K线获取: {len(code_kline_cache)} 只有效 (含{reused_count}只跨日期复用)")
    if missing_count > 0:
        fail_rate = missing_count / len(codes_to_fetch) * 100 if codes_to_fetch else 0
        print(f"  ⚠️ [回测K线] {missing_count}/{len(codes_to_fetch)} 组合获取失败(腾讯+新浪+iTick兜底均无数据)，失败率{fail_rate:.1f}%")
        if fail_rate >= 50:
            print(f"  ❌ [回测K线] 失败率≥50%，回测样本大面积 no_data，指标将严重失真，请检查K线数据源")

    trades = []
    excluded_weak = 0  # @since v6.25.0: 行业负面清单跳过的历史推荐计数
    for h in history:
        code = h.get('code', '')
        strategy = h.get('strategy', '?')
        entry = h.get('entry') or 0
        # @since v6.20.16: 报表分组优先 run_date(实际运行日历日)，无则回退 date(=data_date)，再回退 prediction_date(兼容历史)
        date = h.get('run_date') or h.get('date') or h.get('prediction_date', '')
        pred_date = h.get('prediction_date', '')
        # @since v6.20.12: 包含已按 date 过滤，故以 date 判空(缺运行日则跳过)，pred_date 缺失时仅标记无数据
        if not code or not entry or not date:
            continue
        # @since v6.25.0: 行业负面清单——弱势行业历史推荐跳过，回测口径与主脚本筛选器一致
        if h.get('industry', '') in _WEAK_INDUSTRIES:
            excluded_weak += 1
            continue

        sl = round(entry * _STRATEGY_STOP_LOSS.get(strategy, 0.96), 2)
        tp = round(entry * _STRATEGY_TAKE_PROFIT.get(strategy, 1.05), 2)

        klines = code_kline_cache.get((code, pred_date), {}) if pred_date else {}
        post_klines = [k for d, k in sorted(klines.items()) if d >= pred_date] if pred_date else []
        trade = _simulate_trade(entry, sl, tp, post_klines, hold_days)
        trade['code'] = code
        trade['name'] = h.get('name', '')
        trade['strategy'] = strategy
        trade['industry'] = h.get('industry', '')
        trade['entry'] = entry
        trade['stop_loss'] = sl
        trade['take_profit'] = tp
        trade['date'] = date                  # @since v6.20.16: 报表分组/日期列用 run_date(实际运行日历日)，旧记录回退 data_date
        trade['prediction_date'] = pred_date  # 买入日，仅供K线起点与参考
        trade['score'] = h.get('score', 0)
        trade['is_champion'] = (code in all_champion_codes)  # @since v6.22.14: 标记所有历史冠军标的
        # @since v6.28.0: 传递影子来源标记——禁用策略影子样本(G/I)在报告单独展示
        if h.get('_shadow_src'):
            trade['_shadow_src'] = True
        # @since v6.20.12: 买入日尚未收盘(prediction_date>=today) → 仅展示、不计入胜负(避免盘中噪声污染胜率)
        # @since v6.21.2: 修复8月10日回测无数据——买入日当天若有K线数据(市场已收盘)则正常模拟，不标记no_data
        if pred_date and pred_date >= today_str:
            has_pred_kline = any(k['date'] == pred_date for k in post_klines) if pred_date else False
            if not has_pred_kline:
                trade['result'] = 'no_data'
                trade['exit_reason'] = 'holding'
                trade['return_pct'] = 0.0
                trade['exit_price'] = entry
                trade['hold_days'] = 0
                trade['is_holding'] = True
        trades.append(trade)

    metrics = _compute_metrics(trades)

    strategy_trades = defaultdict(list)
    for t in trades:
        strategy_trades[t['strategy']].append(t)
    strategy_metrics = {s: _compute_metrics(ts) for s, ts in strategy_trades.items()}

    industry_trades = defaultdict(list)
    for t in trades:
        industry_trades[t['industry']].append(t)
    industry_metrics = {i: _compute_metrics(ts) for i, ts in industry_trades.items()}

    # @since v6.22.14: 皇冠回测——统计所有历史冠军标的的交易
    champion_trades = [t for t in trades if all_champion_codes and t['code'] in all_champion_codes]
    # @since v6.22.17: 皇冠回测去重——皇冠权责基准：一个运行日仅保留一个标的，杜绝"重复日期"。
    #   先按(运行日,标的)剔除同标的同日多策略，再按运行日合并多标的为当日唯一代表标的，跨日完整历史仍全保留。
    # @since v6.22.18: 按"一个日期一个标的"收敛——同一运行日的所有冠军标的仅保留一个代表标的。
    #   代表记录选取：实际成功率(win/loss)>未成交/无数据，其次评分高者优先，保持原相对顺序。
    if champion_trades:
        def _rep_rank(_x):
            _res_ok = 0 if _x.get('result') in ('win', 'loss') else 1
            return (_res_ok, -float(_x.get('score') or 0))
        # 第一层：同一(运行日,标的)去重（剔除同名标的同日多策略）
        _champ_by_date_code = {}
        for _t in champion_trades:
            _k = (_t.get('date'), _t.get('code'))
            _cur = _champ_by_date_code.get(_k)
            if _cur is None:
                _champ_by_date_code[_k] = _t
            elif _rep_rank(_t) < _rep_rank(_cur):
                _champ_by_date_code[_k] = _t
        champion_trades = list(_champ_by_date_code.values())
        # 第二层：同一运行日仅保留一个标的（一个日期一个标的，杜绝重复日期）
        _champ_by_date = {}
        for _t in champion_trades:
            _k = _t.get('date')
            _cur = _champ_by_date.get(_k)
            if _cur is None:
                _champ_by_date[_k] = _t
            elif _rep_rank(_t) < _rep_rank(_cur):
                _champ_by_date[_k] = _t
        champion_trades = list(_champ_by_date.values())
        print(f"  皇冠回测去重: 明细收敛至 {len(champion_trades)} 条(一个运行日一个标的，无重复日期)")
    champion_metrics = _compute_metrics(champion_trades) if champion_trades else None
    if champion_trades:
        print(f"  皇冠回测: {champion_metrics['total']}笔 | 胜率{champion_metrics['win_rate']}% | "
              f"均收{champion_metrics['avg_return']}% | {len(all_champion_codes)}只冠军标的")

    print(f"  回测结果: {metrics['total']}笔 | 胜率{metrics['win_rate']}% | "
          f"均收{metrics['avg_return']}% | 盈亏比{metrics['profit_factor']} | 夏普{metrics['sharpe']}"
          f" | 限价未成交{metrics.get('no_entry', 0)}笔(不计入胜负)")

    return {
        'all_trades': trades, 'metrics': metrics,
        'strategy_metrics': strategy_metrics, 'industry_metrics': industry_metrics,
        'champion_trades': champion_trades, 'champion_metrics': champion_metrics,  # @since v6.16.12
        'all_champion_codes': all_champion_codes,  # @since v6.22.14: 所有冠军标的代码集合
    }


def generate_backtest_report(bt_result, output_path=None):
    """生成回测报告（Markdown格式）"""
    if output_path is None:
        output_path = os.path.join(DATA_DIR, '回测报告.md')

    metrics = bt_result.get('metrics', {})
    strategy_metrics = bt_result.get('strategy_metrics', {})
    industry_metrics = bt_result.get('industry_metrics', {})
    trades = bt_result.get('all_trades', [])

    if not trades:
        with open(output_path, 'w', encoding='utf-8') as f:
            f.write('# 历史回测报告\n\n暂无回测数据。\n\n## 回测说明\n\n- 回测使用保留期内（≥4周）推荐历史。\n- 单笔最大持仓10个交易日。\n- 按推荐时的进场、止损、止盈价格进行模拟。\n- 遵循A股T+1规则，买入当日不检查止盈止损出场。\n- 出场优先级：止盈 > 移动止损(保本) > 固定止损。移动止损盈利达TP50%激活。\n- 持仓3天收盘仍亏损按时间止损离场。\n- 回测未计入滑点、手续费、涨跌停无法成交、真实排队成交等因素，仅供参考。\n')
        return output_path

    today_str = (datetime.now() + timedelta(hours=8)).strftime('%Y-%m-%d')  # @since v6.13.10: 北京时间
    # @since v6.16.14: 计算样本日期范围
    sample_dates = sorted(set(t.get('date', '') for t in trades if t.get('date')))  # @since v6.20.12: 按运行日分组
    date_range = f"{sample_dates[0]} ~ {sample_dates[-1]}" if len(sample_dates) >= 2 else (sample_dates[0] if sample_dates else 'N/A')
    lines = [
        f"# A股短线筛选 — 历史回测报告",
        f"",
        f"- **生成日期**: {today_str}",
        f"- **样本日期范围**: {date_range}（{len(sample_dates)}个交易日）",
        f"- **回测周期**: 最近保留期（≥4周，实际样本区间见上方日期范围）",
        f"- **最大持仓**: 10个交易日",
        f"",
        "## 回测说明",
        f"",
        "- **样本来源**：保留期内（≥4周）推荐历史，按当时推荐标的、策略、进场价、止损价、止盈价回放后续K线。",
        "- **出场规则**：单笔最大持仓10个交易日；出场优先级为 止盈 > 移动止损(保本) > 固定止损。移动止损在盈利达止盈目标50%时激活，将止损上移至保本价；持仓第3天收盘仍亏损则按时间止损离场。",
        "- **T+1处理**：遵循A股T+1规则，买入当日不检查止盈止损出场，从下一交易日起判断。",
        "- **结果含义**：`win`为盈利样本，`loss`为亏损样本，`no_entry`为限价单未成交（次日最低价>进场价，买单无法成交，不计入胜负统计），`no_data`为后续K线不足或无法形成有效模拟。",
        "- **指标说明**：胜率为盈利样本占有效样本比例（不含no_entry和no_data）；盈亏比为总盈利绝对值/总亏损绝对值；夏普为单笔收益均值相对波动的简化指标。",
        "- **局限性**：未计入滑点、手续费、涨跌停无法成交、真实排队成交、资金容量和盘中流动性冲击，回测结果不代表未来表现。",
        f"",
        "## 一、综合指标",
        f"",
        f"| 指标 | 数值 |",
        f"|------|------|",
        f"| 总交易笔数 | {metrics['total']} |",
        f"| 胜率 | {metrics['win_rate']}% |",
        f"| 平均收益率 | {metrics['avg_return']}% |",
        f"| 平均盈利 | {metrics['avg_win']}% |",
        f"| 平均亏损 | {metrics['avg_loss']}% |",
        f"| 盈亏比 | {metrics['profit_factor']} |",
        f"| 最大回撤 | {metrics['max_drawdown']}% |",
        f"| 夏普比率 | {metrics['sharpe']} |",
        f"| 平均持仓天数 | {metrics['avg_hold_days']}天 |",
        f"| 无数据笔数 | {metrics['no_data']} |",
        f"| 限价未成交 | {metrics.get('no_entry', 0)} |",
        f"",
        "## 二、策略维度",
        f"",
        "| 策略 | 笔数 | 胜率 | 均收 | 盈亏比 | 夏普 |",
        "|------|------|------|------|--------|------|",
    ]
    for s in sorted(strategy_metrics.keys()):
        sm = strategy_metrics[s]
        sname = _STRATEGY_NAMES.get(s, s)
        lines.append(f"| {s} {sname} | {sm['total']} | {sm['win_rate']}% | {sm['avg_return']}% | {sm['profit_factor']} | {sm['sharpe']} |")
    # @since v6.28.0: 影子追踪——禁用策略(G/I)回测板块, 单列展示重算胜率供解禁评估
    shadow_metrics = strategy_metrics.get('disabled_shadow')
    shadow_trades = [t for t in trades if t.get('_shadow_src')]
    if shadow_trades:
        shadow_m = _compute_metrics(shadow_trades)
        # @since v6.29.0: 读取当前禁用集合(代码默认G/I), 展示解禁规则
        _dis_st = _safe_read_json(os.path.join(DATA_DIR, '策略禁启用状态.json'), {})
        _cur_dis = (','.join(sorted(_dis_st['disabled'])) if isinstance(_dis_st.get('disabled'), list) and _dis_st['disabled'] else 'G,I')
        lines.extend([
            "", "## 二-B、禁用策略影子回测（@since v6.28.0）", "",
            f"> 当前禁用策略: `{_cur_dis}`。以下策略的历史信号持续影子追踪并重算胜率，用于评估是否具备解禁条件。解禁规则(@since v6.29.0)：影子回测胜率≥50%且样本≥5即自动移出禁用集合，下一次运行恢复正常参与。该板块仅作研究参考，不构成正式推荐。",
            "",
            "| 策略 | 影子笔数 | 胜率 | 均收 | 盈亏比 | 夏普 |",
            "|------|------|------|------|--------|------|",
        ])
        for s in sorted({t.get('strategy') for t in shadow_trades}):
            ts = [t for t in shadow_trades if t.get('strategy') == s]
            sm = _compute_metrics(ts)
            sname = _STRATEGY_NAMES.get(s, s)
            lines.append(f"| {s} {sname}⚠️禁用 | {sm['total']} | {sm['win_rate']}% | {sm['avg_return']}% | {sm['profit_factor']} | {sm['sharpe']} |")
        lines.append("")

    lines.extend([
        "", "## 三、行业维度", "",
        "| 行业 | 笔数 | 胜率 | 均收 | 盈亏比 |",
        "|------|------|------|------|--------|",
    ])
    for ind in sorted(industry_metrics.keys(), key=lambda x: -industry_metrics[x]['total']):
        im = industry_metrics[ind]
        lines.append(f"| {ind} | {im['total']} | {im['win_rate']}% | {im['avg_return']}% | {im['profit_factor']} |")

    lines.extend([
        "", "## 四、最近交易明细", "",
        "| 日期 | 标的 | 代码 | 策略 | 行业 | 进场 | 结果 | 出场 | 收益 | 持仓 |",
        "|------|------|------|------|------|------|------|------|------|------|"
    ])
    # @since v6.22.25: 扩大采样范围——每日期最多50条、累计最多200条，展示更完整的交易明细
    recent = []
    for date_key in sorted(set(t.get('date', '') for t in trades), reverse=True):
        day_trades = [t for t in trades if t.get('date') == date_key]
        day_trades_sorted = sorted(day_trades, key=lambda x: abs(x.get('return_pct', 0)), reverse=True)
        recent.extend(day_trades_sorted[:50])
        if len(recent) >= 200:
            break
    recent = recent[:200]
    # @since v6.22.8: 确保冠军交易始终出现在Markdown交易明细表中
    _recent_keys_md = set((t['code'], t['date'], t['strategy']) for t in recent)
    for t in trades:
        if t.get('is_champion') and (t['code'], t['date'], t['strategy']) not in _recent_keys_md:
            recent.append(t)
            _recent_keys_md.add((t['code'], t['date'], t['strategy']))
    for t in recent:
        if t['result'] == 'win':
            res_emoji = '\U0001f7e2'
        elif t['result'] == 'no_entry':
            res_emoji = '\u26aa'
        else:
            res_emoji = '\U0001f534' if t['result'] == 'loss' else '\u26aa'
        lines.append(
            f"| {t['date']} | {t['name']} | {t['code']} | {t['strategy']} | "
            f"{t['industry']} | {t['entry']:.2f} | {res_emoji}{t['result']} | "
            f"{t['exit_price']:.2f} | {t['return_pct']:+.2f}% | {t['hold_days']}天 |"
        )

    lines.extend([
        "",
        f"> \u26a0\ufe0f 免责声明：回测结果不代表未来表现，仅供参考。",
        f"> 版本: {BUILTIN_VERSION} | 生成: {today_str}",
    ])

    with open(output_path, 'w', encoding='utf-8') as f:
        f.write('\n'.join(lines))

    print(f"  回测报告: {output_path}")
    return output_path


# ============================================================
# @since v6.12.13: 回测标记查找、HTML报告、飞书推送
# ============================================================

def _build_backtest_lookup(bt_result):
    """构建 代码→历史回测汇总 的查找字典，供筛选结果表格标记回测结果
    @since v6.13.38: no_entry独立统计，不计入win/loss
    @since v6.22.20: 优先使用推荐历史中的真实收益(real_return_pct)，
    当真实收益数据存在时，以真实收益替代模拟回测的 last_result/last_return/avg_return，
    并在 lookup 中标记 has_real_data=True，实现监控/统计切换真实口径。"""
    trades = bt_result.get('all_trades', [])
    if not trades:
        return {}
    code_trades = defaultdict(list)
    for t in trades:
        code_trades[t['code']].append(t)
    lookup = {}
    for code, ts in code_trades.items():
        total = len(ts)
        wins = sum(1 for t in ts if t['result'] == 'win')
        losses = sum(1 for t in ts if t['result'] == 'loss')
        no_data = sum(1 for t in ts if t['result'] == 'no_data')
        no_entry_count = sum(1 for t in ts if t['result'] == 'no_entry')
        # @since v6.22.28: 结果序列——按时间顺序生成图标，每个样本对应一个图标
        results_seq = [t['result'] for t in ts]
        valid = [t for t in ts if t['result'] not in ('no_data', 'no_entry')]
        avg_ret = sum(t['return_pct'] for t in valid) / len(valid) if valid else 0
        # @since v6.16.27: 从后往前找最后一个有效交易，避免fallback到no_data/no_entry失真
        last_valid = None
        for t in reversed(ts):
            if t['result'] not in ('no_data', 'no_entry'):
                last_valid = t
                break
        last = last_valid if last_valid else ts[-1]

        # @since v6.22.20: 优先使用真实收益——从推荐历史文件中查找该代码的真实收益记录
        real_ret = None
        real_has_data = False
        try:
            _data_dir = os.environ.get('LV_DATA_DIR', '/workspace')
            for _f in sorted(os.listdir(_data_dir)):
                if _f.startswith('推荐历史_') and _f.endswith('.json'):
                    _recs = _safe_read_json(os.path.join(_data_dir, _f), [])
                    for _r in _recs:
                        if _r.get('type') == 'recommendation' and _r.get('code') == code:
                            if _r.get('real_return_pct') is not None:
                                _rr = _r['real_return_pct']
                                if real_ret is None:
                                    real_ret = _rr
                                    real_has_data = True
                                # 取最新的真实收益（优先 prediction_date 最新的）
        except Exception:
            pass

        if real_has_data and real_ret is not None:
            # 真实口径：用真实收益替代模拟结果
            real_result = 'win' if real_ret > 0 else 'loss'
            # 仅覆盖 last_result/last_return，保留回测的统计量作为参考
            lookup[code] = {
                'total': total, 'wins': wins, 'losses': losses, 'no_data': no_data,
                'no_entry': no_entry_count,
                'avg_return': round(avg_ret, 2),
                'last_result': real_result,
                'last_return': real_ret,
                'last_date': last.get('date', ''),
                'has_real_data': True,
                'real_return': real_ret,
                'results_seq': results_seq,
            }
        else:
            lookup[code] = {
                'total': total, 'wins': wins, 'losses': losses, 'no_data': no_data,
                'no_entry': no_entry_count,
                'avg_return': round(avg_ret, 2),
                'last_result': last['result'], 'last_return': last['return_pct'],
                'last_date': last.get('date', ''),
                'has_real_data': False,
                'results_seq': results_seq,
            }
    return lookup


def _champion_html(champion_trades, champion_metrics, all_champion_codes=None):
    """@since v6.16.12: 生成皇冠回测HTML板块; @since v6.22.14: 展示所有历史冠军标的"""
    if not champion_trades or not champion_metrics:
        return '<div style="color:#94a3b8;padding:1rem;text-align:center">暂无皇冠回测数据（历史推荐中尚未标记冠军标的）</div>'

    c = champion_metrics
    champ_count = len(all_champion_codes) if all_champion_codes else 1
    # 指标卡片
    cards = f'''<div class="metrics-grid">
    <div class="metric-card"><div class="metric-label">总交易</div><div class="metric-value">{c['total']}笔</div></div>
    <div class="metric-card"><div class="metric-label">胜率</div><div class="metric-value{" win" if c['win_rate']>=50 else ""}" style="color:{'#22c55e' if c['win_rate']>=50 else '#ef4444'}">{c['win_rate']}%</div></div>
    <div class="metric-card"><div class="metric-label">平均收益</div><div class="metric-value{" win" if c['avg_return']>=0 else " loss"}" style="color:{'#22c55e' if c['avg_return']>=0 else '#ef4444'}">{c['avg_return']}%</div></div>
    <div class="metric-card"><div class="metric-label">盈亏比</div><div class="metric-value">{c['profit_factor']}</div></div>
    <div class="metric-card"><div class="metric-label">夏普</div><div class="metric-value">{c['sharpe']}</div></div>
    <div class="metric-card"><div class="metric-label">最大回撤</div><div class="metric-value loss">{c['max_drawdown']}%</div></div>
    <div class="metric-card"><div class="metric-label">平均盈利</div><div class="metric-value win">{c['avg_win']}%</div></div>
    <div class="metric-card"><div class="metric-label">平均亏损</div><div class="metric-value loss">{c['avg_loss']}%</div></div>
    <div class="metric-card"><div class="metric-label">平均持仓</div><div class="metric-value">{c['avg_hold_days']}天</div></div>
</div>'''

    # 冠军交易明细表
    rows = ''
    for t in reversed(sorted(champion_trades, key=lambda x: str(x.get('date', '')))):  # @since v6.20.12: 按运行日排序
        name = t.get('name', '')
        code = t.get('code', '')
        strategy = t.get('strategy', '')
        industry = t.get('industry', '')
        entry = t.get('entry', 0)
        result = t.get('result', '')
        exit_price = t.get('exit_price', 0)
        ret = t.get('return_pct', 0)
        hold = t.get('hold_days', 0)
        pred_date = t.get('date', '')  # @since v6.20.12: 运行日
        # 结果标签和样式：与主交易明细表一致（中文+no_entry/no_data处理）
        if result == 'win':
            result_cls = 'win'
            result_label = '\u76c8\u5229'
        elif result == 'no_entry':
            result_cls = 'nodata'
            result_label = '\u672a\u6210\u4ea4'
        else:
            result_cls = 'loss' if result == 'loss' else 'nodata'
            result_label = '\u4e8f\u635f' if result == 'loss' else '\u65e0\u6570\u636e'
        ret_sign = '+' if ret >= 0 else ''
        url = f"https://quote.eastmoney.com/sh{code}.html" if str(code).startswith('6') else f"https://quote.eastmoney.com/sz{code}.html"
        rows += f'''<tr class="champion-row">
        <td>{pred_date}</td><td><a href="{url}" target="_blank">{html.escape(name)}</a></td><td>{code}</td>
        <td>{strategy}</td><td>{industry}</td><td>{entry:.2f}</td>
        <td class="{result_cls}">{result_label}</td><td>{exit_price:.2f}</td>
        <td class="{result_cls}">{ret_sign}{ret:.2f}%</td><td>{hold}天</td></tr>'''

    return f'''{cards}
<div class="section"><h3 style="margin-top:1.5rem">冠军交易明细 <span style="font-size:.7rem;color:#94a3b8;font-weight:400">展示{champ_count}只历史冠军标的全部交易</span></h3>
<table class="champion-trades"><thead><tr><th>日期</th><th>标的</th><th>代码</th><th>策略</th><th>行业</th><th>进场</th><th>结果</th><th>出场</th><th>收益</th><th>持仓</th></tr></thead>
<tbody>{rows}</tbody></table>
</div>'''


def generate_backtest_html(bt_result, output_path=None):
    """生成自包含HTML回测报告（含图表可视化）
    @since v6.16.12: 新增👑皇冠回测板块"""
    if output_path is None:
        output_path = os.path.join(DATA_DIR, '回测报告.html')

    metrics = bt_result.get('metrics', {})
    strategy_metrics = bt_result.get('strategy_metrics', {})
    industry_metrics = bt_result.get('industry_metrics', {})
    trades = bt_result.get('all_trades', [])
    champion_trades = bt_result.get('champion_trades', [])  # @since v6.16.12
    champion_metrics = bt_result.get('champion_metrics')     # @since v6.16.12
    today_str = (datetime.now() + timedelta(hours=8)).strftime('%Y-%m-%d')  # @since v6.13.10: 北京时间

    if not trades:
        html = f'''<!DOCTYPE html><html lang="zh-CN"><head><meta charset="UTF-8"><title>历史回测报告</title>
<style>body{{font-family:"Noto Sans CJK SC","WenQuanYi Micro Hei",sans-serif;max-width:900px;margin:40px auto;padding:20px;background:#f8fafc;color:#1e293b}}h1{{color:#2563eb}}</style></head>
<body><h1>历史回测报告</h1><p>暂无回测数据。</p><h2>回测说明</h2><ul><li>回测使用保留期内（≥4周）推荐历史。</li><li>单笔最大持仓10个交易日。</li><li>按推荐时的进场、止损、止盈价格进行模拟。</li><li>遵循A股T+1规则，买入当日不检查止盈止损出场。</li><li>回测未计入滑点、手续费、涨跌停无法成交、真实排队成交等因素，仅供参考。</li><li>v6.13.14新增：移动止损(盈利达TP50%保本)、时间止损(持仓3天仍亏损离场)。</li></ul><p style="color:#94a3b8">版本: {BUILTIN_VERSION} | 生成: {today_str}</p></body></html>'''
        with open(output_path, 'w', encoding='utf-8') as f:
            f.write(html)
        return output_path

    # 综合指标卡片
    card_items = [
        ('总交易', f"{metrics['total']}笔"),
        ('胜率', f"{metrics['win_rate']}%"),
        ('平均收益', f"{metrics['avg_return']}%"),
        ('盈亏比', f"{metrics['profit_factor']}"),
        ('夏普', f"{metrics['sharpe']}"),
        ('最大回撤', f"{metrics['max_drawdown']}%"),
        ('平均盈利', f"{metrics['avg_win']}%"),
        ('平均亏损', f"{metrics['avg_loss']}%"),
        ('平均持仓', f"{metrics['avg_hold_days']}天"),
    ]
    cards_html = ''
    for label, value in card_items:
        cards_html += f'<div class="metric-card"><div class="metric-label">{label}</div><div class="metric-value">{value}</div></div>'

    # 策略维度表
    strategy_rows = ''
    for s in sorted(strategy_metrics.keys()):
        sm = strategy_metrics[s]
        sname = _STRATEGY_NAMES.get(s, s)
        wr = sm['win_rate']
        wr_cls = 'win' if wr >= 50 else 'loss'
        strategy_rows += f'''<tr><td><span class="badge">{s}</span> {sname}</td>
        <td>{sm['total']}</td><td class="{wr_cls}">{wr}%</td>
        <td>{sm['avg_return']}%</td><td>{sm['profit_factor']}</td><td>{sm['sharpe']}</td></tr>'''

    # 行业维度表
    industry_rows = ''
    for ind in sorted(industry_metrics.keys(), key=lambda x: -industry_metrics[x]['total']):
        im = industry_metrics[ind]
        wr = im['win_rate']
        wr_cls = 'win' if wr >= 50 else 'loss'
        industry_rows += f'''<tr><td>{ind}</td><td>{im['total']}</td>
        <td class="{wr_cls}">{wr}%</td><td>{im['avg_return']}%</td><td>{im['profit_factor']}</td></tr>'''

    # 交易明细表
    trade_rows = ''
    # @since v6.22.25: 扩大采样范围——每日期最多50条、累计最多200条，展示更完整的交易明细
    recent = []
    for date_key in sorted(set(t.get('date', '') for t in trades), reverse=True):
        day_trades = [t for t in trades if t.get('date') == date_key]
        day_trades_sorted = sorted(day_trades, key=lambda x: abs(x.get('return_pct', 0)), reverse=True)
        recent.extend(day_trades_sorted[:50])
        if len(recent) >= 200:
            break
    recent = recent[:200]
    # @since v6.22.8: 确保冠军交易始终出现在主交易明细表中，不被均匀采样截断
    _recent_keys = set((t['code'], t['date'], t['strategy']) for t in recent)
    for t in trades:
        if t.get('is_champion') and (t['code'], t['date'], t['strategy']) not in _recent_keys:
            recent.append(t)
            _recent_keys.add((t['code'], t['date'], t['strategy']))
    for t in recent:
        if t['result'] == 'win':
            res_cls = 'win'
            res_label = '\u76c8\u5229'
        elif t['result'] == 'no_entry':
            res_cls = 'nodata'
            res_label = '\u672a\u6210\u4ea4'
        else:
            res_cls = 'loss' if t['result'] == 'loss' else 'nodata'
            res_label = '\u4e8f\u635f' if t['result'] == 'loss' else '\u65e0\u6570\u636e'
        ret_sign = '+' if t['return_pct'] >= 0 else ''
        trade_rows += f'''<tr><td>{t['date']}</td><td>{t['name']}</td><td>{t['code']}</td>
        <td>{t['strategy']}</td><td>{t['industry']}</td><td>{t['entry']:.2f}</td>
        <td class="{res_cls}">{res_label}</td><td>{t['exit_price']:.2f}</td>
        <td class="{res_cls}">{ret_sign}{t['return_pct']:.2f}%</td><td>{t['hold_days']}\u5929</td></tr>'''

    html = f'''<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1.0">
<title>A\u80a1\u77ed\u7ebf\u7b5b\u9009 \u2014 \u5386\u53f2\u56de\u6d4b\u62a5\u544a</title>
<style>
*{{margin:0;padding:0;box-sizing:border-box}}
body{{font-family:"Noto Sans CJK SC","WenQuanYi Micro Hei",sans-serif;background:#0f172a;color:#e2e8f0;min-height:100vh}}
.container{{max-width:1100px;margin:0 auto;padding:30px 20px}}
.header{{text-align:center;padding:40px 0 30px}}
.header h1{{font-size:28px;color:#38bdf8;margin-bottom:8px}}
.header .meta{{color:#94a3b8;font-size:14px}}
.metrics-grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin-bottom:30px}}
.metric-card{{background:#1e293b;border-radius:10px;padding:16px;text-align:center;border:1px solid #334155}}
.metric-label{{color:#94a3b8;font-size:12px;margin-bottom:6px}}
.metric-value{{color:#e2e8f0;font-size:22px;font-weight:700}}
.section{{background:#1e293b;border-radius:12px;padding:24px;margin-bottom:20px;border:1px solid #334155}}
.section h2{{color:#38bdf8;font-size:18px;margin-bottom:16px;padding-bottom:8px;border-bottom:1px solid #334155}}
.note-grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:12px}}
.note-card{{background:#0f172a;border:1px solid #334155;border-radius:10px;padding:14px;color:#cbd5e1;font-size:13px;line-height:1.65}}
.note-card b{{color:#38bdf8}}
table{{width:100%;border-collapse:collapse;font-size:13px}}
th{{background:#0f172a;color:#94a3b8;padding:10px 8px;text-align:left;font-weight:600;white-space:nowrap}}
td{{padding:8px;border-bottom:1px solid #1e293b}}
tr:hover td{{background:rgba(56,189,248,0.05)}}
.badge{{display:inline-block;background:#334155;color:#38bdf8;padding:2px 6px;border-radius:4px;font-size:11px;font-weight:600}}
.win{{color:#22c55e}}
.loss{{color:#ef4444}}
/* @since v6.16.12: 皇冠回测 */
.champion-row{{background:rgba(234,179,8,0.06);border-left:3px solid #eab308}}
.champion-row:hover{{background:rgba(234,179,8,0.12)}}
.champion-trades th{{background:linear-gradient(135deg,#5c3d0e,#4c2e0e);color:#eab308}}
.nodata{{color:#94a3b8}}
.footer{{text-align:center;color:#64748b;font-size:12px;padding:20px;margin-top:20px}}
@media(max-width:600px){{.metrics-grid{{grid-template-columns:repeat(3,1fr)}}table{{font-size:11px}}}}
</style>
</head>
<body>
<div class="container">
<div class="header">
<h1>\U0001f4ca A\u80a1\u77ed\u7ebf\u7b5b\u9009 \u2014 \u5386\u53f2\u56de\u6d4b\u62a5\u544a</h1>
<p class="meta">\u751f\u6210\u65e5\u671f: {today_str} | \u56de\u6d4b\u5468\u671f: \u6700\u8fd1\u4fdd\u7559\u671f(\u22654\u5468) | \u6700\u5927\u6301\u4ed3: 10\u4e2a\u4ea4\u6613\u65e5</p>
</div>

<div class="metrics-grid">{cards_html}</div>

<div class="section">
<h2>回测说明</h2>
<div class="note-grid">
<div class="note-card"><b>样本来源</b><br>保留期内（≥4周）推荐历史，按当时推荐标的、策略、进场价、止损价、止盈价回放后续K线。</div>
<div class="note-card"><b>出场规则</b><br>单笔最大持仓10个交易日；若盘中触及止损或止盈，按对应价格出场；若到期未触发，按持仓期末收盘价计算。</div>
<div class="note-card"><b>T+1处理</b><br>遵循A股T+1规则，买入当日不检查止盈止损出场，从下一交易日起判断。</div>
<div class="note-card"><b>结果含义</b><br>win为盈利样本，loss为亏损样本，no_entry为限价单未成交（次日最低价>进场价，不计入胜负），no_data为后续K线不足。</div>
<div class="note-card"><b>指标说明</b><br>胜率为盈利样本占有效样本比例；盈亏比为总盈利绝对值/总亏损绝对值；夏普为单笔收益均值相对波动的简化指标。</div>
<div class="note-card"><b>局限性</b><br>未计入滑点、手续费、涨跌停无法成交、真实排队成交、资金容量和盘中流动性冲击。</div>
</div>
</div>

<div class="section">
<h2>👑 皇冠回测 <span style="font-size:.7rem;color:#94a3b8;font-weight:400">全部历史冠军标的独立统计</span></h2>{
_champion_html(champion_trades, champion_metrics, bt_result.get('all_champion_codes'))
}
</div>

<div class="section">
<h2>\u7b56\u7565\u7ef4\u5ea6</h2>
<table><thead><tr><th>\u7b56\u7565</th><th>\u7b14\u6570</th><th>\u80dc\u7387</th><th>\u5747\u6536</th><th>\u76c8\u4e8f\u6bd4</th><th>\u590f\u666e</th></tr></thead>
<tbody>{strategy_rows}</tbody></table>
</div>

<div class="section">
<h2>\u884c\u4e1a\u7ef4\u5ea6</h2>
<table><thead><tr><th>\u884c\u4e1a</th><th>\u7b14\u6570</th><th>\u80dc\u7387</th><th>\u5747\u6536</th><th>\u76c8\u4e8f\u6bd4</th></tr></thead>
<tbody>{industry_rows}</tbody></table>
</div>

<div class="section">
<h2>\u6700\u8fd1\u4ea4\u6613\u660e\u7ec6</h2>
<table><thead><tr><th>\u65e5\u671f</th><th>\u6807\u7684</th><th>\u4ee3\u7801</th><th>\u7b56\u7565</th><th>\u884c\u4e1a</th><th>\u8fdb\u573a</th><th>\u7ed3\u679c</th><th>\u51fa\u573a</th><th>\u6536\u76ca</th><th>\u6301\u4ed3</th></tr></thead>
<tbody>{trade_rows}</tbody></table>
</div>

<div class="footer">
<p>\u26a0\ufe0f \u514d\u8d23\u58f0\u660e\uff1a\u56de\u6d4b\u7ed3\u679c\u4e0d\u4ee3\u8868\u672a\u6765\u8868\u73b0\uff0c\u4ec5\u4f9b\u53c2\u8003\u3002</p>
<p>\u7248\u672c: {BUILTIN_VERSION} | \u751f\u6210: {today_str}</p>
</div>
</div>
</body>
</html>'''

    with open(output_path, 'w', encoding='utf-8') as f:
        f.write(html)
    print(f"  回测HTML: {output_path}")
    return output_path


def push_backtest_to_feishu(bt_result):
    """推送回测核心指标到飞书卡片消息"""
    webhook = os.environ.get('FEISHU_WEBHOOK', '')
    if not webhook:
        webhook_path = os.path.join(DATA_DIR, '.feishu_webhook')
        try:
            with open(webhook_path, 'r', encoding='utf-8') as f:
                webhook = f.read().strip()
        except (FileNotFoundError, PermissionError):
            pass
    if not webhook:
        print("  飞书Webhook未配置，跳过回测推送")
        return False

    try:
        metrics = bt_result.get('metrics', {})
        if not metrics or metrics.get('total', 0) == 0:
            print("  无回测数据，跳过飞书推送")
            return False
        # @since v6.13.13: 全部no_data时也推送概要（修复回测0笔时飞书无推送问题）

        today_str = (datetime.now() + timedelta(hours=8)).strftime('%Y-%m-%d')  # @since v6.13.10: 北京时间
        pb = "https://lc132.github.io/lv"
        bt_url = f"{pb}/backtest/"  # @since v6.13.18: GitHub Pages不支持中文文件名，统一使用backtest/目录

        # 策略TOP3（按胜率）
        strategy_metrics = bt_result.get('strategy_metrics', {})
        top_strats = sorted(strategy_metrics.items(), key=lambda x: -x[1].get('win_rate', 0))[:3]
        top_strat_lines = []
        for s, sm in top_strats:
            sname = _STRATEGY_NAMES.get(s, s)
            top_strat_lines.append(f"**{s} {sname}**: 胜率{sm['win_rate']}% | {sm['total']}笔 | 均收{sm['avg_return']}%")
        top_strat_text = '\n'.join(top_strat_lines) if top_strat_lines else '无数据'

        card = {
            "msg_type": "interactive",
            "card": {
                "header": {
                    "title": {"tag": "plain_text", "content": f"\U0001f4c8 历史回测报告 — {today_str}"},
                    "template": "blue"
                },
                "elements": [
                    {"tag": "div", "text": {"tag": "lark_md",
                        "content": f"**回测周期**: 最近保留期(≥4周) | **最大持仓**: 10个交易日 | **总交易**: {metrics['total']}笔 | **限价未成交**: {metrics.get('no_entry', 0)}笔"}},
                    {"tag": "hr"},
                    {"tag": "div", "text": {"tag": "lark_md",
                        "content": f"胜率: **{metrics['win_rate']}%** | 均收: **{metrics['avg_return']}%** | 盈亏比: **{metrics['profit_factor']}** | 夏普: **{metrics['sharpe']}**"}},
                    {"tag": "hr"},
                    {"tag": "div", "text": {"tag": "lark_md",
                        "content": f"平均盈利: {metrics['avg_win']}% | 平均亏损: {metrics['avg_loss']}% | 最大回撤: {metrics['max_drawdown']}% | 平均持仓: {metrics['avg_hold_days']}天"}},
                    {"tag": "hr"},
                    {"tag": "div", "text": {"tag": "lark_md", "content": f"**策略TOP3**:\n{top_strat_text}"}},
                    {"tag": "hr"},
                    {"tag": "div", "text": {"tag": "lark_md", "content": f"\U0001f4ca [**查看完整回测报告（HTML）**]({bt_url})"}},
                    {"tag": "note", "elements": [{"tag": "plain_text", "content": "\u26a0\ufe0f 回测结果不代表未来表现，仅供参考"}]}
                ]
            }
        }
        req = urllib.request.Request(webhook, data=json.dumps(card, ensure_ascii=False).encode('utf-8'),
                                     headers={'Content-Type': 'application/json'}, method='POST')
        with urllib.request.urlopen(req, timeout=10, context=_BT_SSL_CTX) as resp:
            result = json.loads(resp.read())
        if result.get('code') == 0:
            print(f"  回测飞书推送: \u2705")
            return True
        else:
            print(f"  回测飞书推送失败: {result.get('msg', '')}")
            return False
    except Exception as e:
        print(f"  回测飞书推送异常: {str(e)[:80]}")
        return False