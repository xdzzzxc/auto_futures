# -*- coding: utf-8 -*-
"""
多仓（原锁仓）持仓行：全平控件 <-> 同行实时盈亏数值 一一对应定位模块
业务背景（同花顺期货通 WPF 持仓面板）：
- 持仓每一行是一个 DataRowView，行内包含：方向(多/空)、合约、手数、价格、盈亏数值、“全平”按钮等 TextBlock。
- “逐笔浮盈”是表头文本，盈亏数值行位于该表头下方，与“全平”处于同一行（top 相同，可能 ±1 像素抖动）。
- 同一行所有控件 hwnd 相同（外层容器），不能用 hwnd 区分行；行绑定依据：top 坐标对齐 + 共同祖先 DataRowView。
仓型判定（按“全平”控件行数）：
- 全平控件 == 1  → 单仓：close_single_position 处理
- 全平控件 >= 2  → 多仓：多仓监控线程逐行独立全平处理
返回约定：
    {
        1: {"close_ctrl": 全平控件对象, "pnl": 盈亏值, "variety": "中文品种名", "direction": "多/空", "ts_code": "合约代码"},
        2: { ... }
    }
- 0 个全平控件 / 窗口无效 / 异常：返回 None
性能优化：控件缓存，行数变化/控件失效时全量重扫
成交确认：点击全平后轮询控件个数，本行成交（个数减少）后再做记录/推送/冷却；最长等待 20 秒超时兜底
"""
import re
import threading
from time import sleep
from datetime import datetime, timedelta
import time
from tools.connect_ths import local_control, is_win_valid
from public import shared_data
from public.print_context import print_context
from sendmsg.pushplus import send_msg
from core.private import append_close_record
from core.trade import reset_temp_params_in_yaml
from public.jiaoyisuo import get_future_info
from core.monitor import get_today_trade_stat

# 缓存轮询参数
RESCAN_INTERVAL = 5
STALE_LIMIT = 3
POS_PANEL_SWITCH_INTERVAL = 5.0
_last_switch_pos_ts = 0.0

# 平仓成交确认：点击全平后最长等待秒数；期间轮询“全平”控件个数，减少即视为本行成交
CLOSE_CONFIRM_TIMEOUT = 20.0
# 成交确认轮询间隔（秒）
CLOSE_CONFIRM_INTERVAL = 1.0

_PNL_RAW_SYMBOLS = {",", "+", "-", ".", " "}
PNL_HEADER_KEYWORDS = ("逐笔浮盈",)
PRICE_HEADER_KEYWORDS = ("开仓均价", "持仓均价", "均价", "最新价", "现价", "结算价", "昨结算")
NON_PNL_HEADER_KEYWORDS = ("盈利价差", "盯市浮盈", "价值", "保证金", "资金占比", "浮盈比例",
                           "总仓", "可用", "今仓", "今可用", "TAS")
COL_OWNER_TOL = 60
PRICE_MAGNITUDE = 1000
PNL_DEVIATION_RATIO = 3.0

CODE_TO_VARIETY = {
    "m": "豆粕",
    "c": "玉米",
    "jd": "鸡蛋",
    "fg": "玻璃",
    "ma": "纯碱",
    "rb": "螺纹钢",
    "cu": "沪铜",
    "au": "沪金",
    "ag": "沪银"
}

# ----------------------------------------------------------------------------
# 控件句柄缓存
# ----------------------------------------------------------------------------
class _PosControlCache:
    def __init__(self):
        self.lock = threading.RLock()
        self.window = None
        self.rows = {}
        self.row_count = 0
        self.stale_cnt = {}
        self.round = 0

    def reset(self):
        self.window = None
        self.rows = {}
        self.row_count = 0
        self.stale_cnt = {}
        self.round = 0

_POS_CACHE = _PosControlCache()


def _wait_close_confirmed(before_count: int, timeout: float = CLOSE_CONFIRM_TIMEOUT) -> bool:
    """
    点击全平后的成交确认内循环：轮询“全平”控件个数，对比点击前个数。
    - 个数减少（< before_count）：本行已成交、控件消失，返回 True；
    - 超时仍未减少：返回 False（上层仍继续后续流程，但打告警，不卡死线程）。
    本循环内只等待界面成交，不做平仓判断、不记录、不推送。
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        sleep(CLOSE_CONFIRM_INTERVAL)
        try:
            data = match_close_and_profit()
            cur_count = len(data) if data else 0
        except Exception as e:
            print_context(f"[close_confirm] 轮询持仓行异常：{str(e)}")
            continue
        if cur_count < before_count:
            print_context(f"[close_confirm] 成交确认：全平控件 {before_count} -> {cur_count}，本行已平仓")
            return True
    print_context(f"[close_confirm] 等待 {timeout:.0f} 秒未检测到持仓行减少（点击前 {before_count} 行），按超时继续后续流程")
    return False


def _is_pnl_text(txt: str) -> bool:
    if txt is None:
        return False
    t = txt.strip()
    if not t:
        return False
    if t in ("--", "-", "—", "暂无"):
        return True
    cleaned = "".join(ch for ch in t if ch not in _PNL_RAW_SYMBOLS)
    return cleaned.isdigit()

def _parse_pnl(txt: str):
    if txt is None:
        return None
    t = txt.strip().replace(",", "")
    try:
        return float(t)
    except (ValueError, TypeError):
        return txt.strip()

def _looks_like_price(raw_txt, val: float) -> bool:
    if raw_txt is None or not isinstance(raw_txt, str):
        return False
    s = raw_txt.strip()
    if "+" not in s and "-" not in s:
        if val >= 1000:
            return True
    return False

def _pnl_is_unreliable(pnl, total_pre_profit, total_pre_loss, raw_txt=None) -> bool:
    if pnl is None:
        return True
    try:
        fv = float(pnl)
    except (TypeError, ValueError):
        return True
    if _looks_like_price(raw_txt, fv):
        return True
    ref = max(abs(total_pre_profit or 0), abs(total_pre_loss or 0))
    if ref > 0 and abs(fv) > ref * PNL_DEVIATION_RATIO:
        return True
    return False

def _col_owner(ctrl_left, header_cols):
    if not header_cols:
        return None
    lefts = [h[0] for h in header_cols]
    owner_idx = 0
    for i, hl in enumerate(lefts):
        if hl <= ctrl_left:
            owner_idx = i
        else:
            break
    if owner_idx > 0:
        mid_left = (lefts[owner_idx - 1] + lefts[owner_idx]) / 2
        if ctrl_left < mid_left:
            owner_idx -= 1
    if owner_idx < len(lefts) - 1:
        mid_right = (lefts[owner_idx] + lefts[owner_idx + 1]) / 2
        if ctrl_left >= mid_right:
            owner_idx += 1
    return header_cols[owner_idx][1]

def _col_is_keyword(col_text: str, keywords) -> bool:
    if not col_text:
        return False
    return any(k in col_text for k in keywords)

def _iter_text_controls(window):
    try:
        return window.descendants(control_type="Text")
    except Exception as e:
        print_context(f"[lock_position_profit] 遍历Text控件异常：{repr(e)}")
        return []

def _find_row_container(ctrl):
    try:
        for anc in ctrl.ancestors():
            anc_name = ""
            try:
                anc_name = anc.window_text() or ""
            except Exception:
                pass
            if "DataRowView" in anc_name:
                return anc
    except Exception:
        pass
    return None

def _match_profit_in_row(close_ctrl, close_rect, text_ctrls, pnl_header_left, header_cols):
    target_top = close_rect.top
    candidates = []

    def _consider(c, r, txt):
        if abs(r.top - target_top) > 1:
            return
        if txt in ("全平", "多", "空", "买多", "卖空"):
            return
        if "%" in txt:
            return
        if not _is_pnl_text(txt):
            return
        owner = _col_owner(r.left, header_cols) if header_cols else None
        if _col_is_keyword(owner, PRICE_HEADER_KEYWORDS):
            return
        if pnl_header_left is not None:
            if _col_is_keyword(owner, NON_PNL_HEADER_KEYWORDS):
                return
            col_dist = abs(r.left - pnl_header_left)
            if col_dist > COL_OWNER_TOL * 2:
                return
            hit_pnl_col = 0 if _col_is_keyword(owner, PNL_HEADER_KEYWORDS) else 1
            signed = 0 if (txt.startswith("+") or txt.startswith("-")) else 1
            candidates.append((hit_pnl_col, col_dist, signed, -r.right, c, txt, owner))
        else:
            candidates.append((0, -r.right, 0, 0, c, txt, owner))

    for c in text_ctrls:
        try:
            if c is close_ctrl:
                continue
            r = c.rectangle()
        except Exception:
            continue
        txt = (c.window_text() or "").strip()
        _consider(c, r, txt)

    if not candidates:
        row_container = _find_row_container(close_ctrl)
        if row_container is not None:
            try:
                for c in row_container.descendants(control_type="Text"):
                    try:
                        r = c.rectangle()
                    except Exception:
                        continue
                    txt = (c.window_text() or "").strip()
                    _consider(c, r, txt)
            except Exception:
                pass
    if not candidates:
        return None, None
    candidates.sort(key=lambda x: (x[0], x[1], x[2], x[3]))
    _, _, _, _, profit_ctrl, profit_text, owner = candidates[0]
    return profit_ctrl, profit_text

def _match_text_in_row(close_ctrl, close_rect, text_ctrls, header_left):
    if header_left is None:
        return None, None
    target_top = close_rect.top
    candidates = []
    for c in text_ctrls:
        try:
            if c is close_ctrl:
                continue
            r = c.rectangle()
        except Exception:
            continue
        if abs(r.top - target_top) > 1:
            continue
        txt = (c.window_text() or "").strip()
        if not txt:
            continue
        dist = abs(r.left - header_left)
        candidates.append((dist, c, txt))
    if not candidates:
        row_container = _find_row_container(close_ctrl)
        if row_container is not None:
            try:
                for c in row_container.descendants(control_type="Text"):
                    txt = (c.window_text() or "").strip()
                    if not txt:
                        continue
                    r = c.rectangle()
                    dist = abs(r.left - header_left)
                    candidates.append((dist, c, txt))
            except Exception:
                pass
    if not candidates:
        return None, None
    candidates.sort(key=lambda x: x[0])
    _, ctrl, txt = candidates[0]
    return ctrl, txt

def _collect_row_all_text(close_ctrl, close_rect, text_ctrls):
    target_top = close_rect.top
    buf = []
    for c in text_ctrls:
        try:
            r = c.rectangle()
        except Exception:
            continue
        if abs(r.top - target_top) > 1:
            continue
        t = (c.window_text() or "").strip()
        if t:
            buf.append(t)
    return " ".join(buf)

def _normalize_direction(raw_txt: str):
    if not raw_txt:
        return None
    s = raw_txt.lower()
    if any(k in s for k in ["多", "买"]):
        return "多"
    if any(k in s for k in ["空", "卖"]):
        return "空"
    return None

_UI_WORDS = {"全平", "反手", "止", "盈", "亏", "多", "空", "买", "卖",
             "多仓", "空仓", "手", "仓", "普通交易", "投机", "交易", "平仓"}

def _parse_variety_from_text(raw: str):
    if not raw:
        return None
    chinese_list = re.findall(r"[\u4e00-\u9fa5]+", raw)
    variety_set = set(CODE_TO_VARIETY.values())
    for item in chinese_list:
        if item in variety_set:
            return item
    for item in chinese_list:
        if item not in _UI_WORDS:
            return item
    m = re.search(r"^([a-zA-Z]+)\d+", raw.replace(" ", ""))
    if m:
        code = m.group(1).lower()
        if code in CODE_TO_VARIETY:
            return CODE_TO_VARIETY[code]
    return None

def _parse_ts_code_from_text(raw: str):
    if not raw:
        return None
    m = re.search(r"([a-zA-Z]+\d{3,4})", raw.replace(" ", ""))
    if m:
        return m.group(1).lower()
    return None

# ----------------------------------------------------------------------------
# 全量定位
# ----------------------------------------------------------------------------
def _full_scan(window):
    global _last_switch_pos_ts
    try:
        text_ctrls = _iter_text_controls(window)
        if not text_ctrls:
            print_context("[lock_position_profit] 未扫描到任何Text控件，返回 None")
            return None, None
        header_alias = {
            "pnl": ["逐笔浮盈"],
            "variety": ["品种", "合约名称", "名称"],
            "direction": ["多空", "买卖", "方向"]
        }
        header_map = {"pnl": None, "variety": None, "direction": None}
        header_cols = []
        _header_keywords = (PNL_HEADER_KEYWORDS + PRICE_HEADER_KEYWORDS + NON_PNL_HEADER_KEYWORDS
                             + ("品种", "合约名称", "名称", "多空", "买卖", "方向"))
        for c in text_ctrls:
            try:
                txt = (c.window_text() or "").strip()
                rect = c.rectangle()
                if _col_is_keyword(txt, PNL_HEADER_KEYWORDS):
                    header_map["pnl"] = rect.left
                elif txt in header_alias["variety"]:
                    header_map["variety"] = rect.left
                elif txt in header_alias["direction"]:
                    header_map["direction"] = rect.left
                if _col_is_keyword(txt, _header_keywords):
                    header_cols.append((rect.left, txt))
            except Exception:
                continue
        header_cols.sort(key=lambda x: x[0])
        close_list = []
        for c in text_ctrls:
            try:
                txt = (c.window_text() or "").strip()
                if txt != "全平":
                    continue
                rect = c.rectangle()
                close_list.append((rect.top, c, rect))
            except Exception:
                continue
        close_list.sort(key=lambda x: x[0])
        if len(close_list) == 0:
            def _parse_money(ctrl):
                if ctrl is None:
                    return None
                try:
                    txt = (ctrl.window_text() or "").strip()
                    digits = "".join(c for c in txt if c in {"0", "1", "2", "3", "4", "5", "6", "7", "8", "9", ".", "-"})
                    return float(digits) if digits else None
                except Exception:
                    return None
            equity_ctrl = avail_ctrl = pos_tab_ctrl = None
            with shared_data.dict_rlock:
                ctrls = getattr(shared_data, "ths_common_control", {}) or {}
                if ctrls.get("权益"):
                    equity_ctrl = ctrls["权益"]
                if ctrls.get("可用资金"):
                    avail_ctrl = ctrls["可用资金"]
                if ctrls.get("持仓"):
                    pos_tab_ctrl = ctrls["持仓"]
            equity_val = _parse_money(equity_ctrl)
            avail_val = _parse_money(avail_ctrl)
            has_position = not (
                equity_val is not None and avail_val is not None
                and abs(equity_val - avail_val) <= 1.0
            )
            if has_position and pos_tab_ctrl is not None:
                now_ts = time.time()
                if now_ts - _last_switch_pos_ts >= POS_PANEL_SWITCH_INTERVAL:
                    # print_context("[lock_position_profit] 检测到存在持仓，但未找到全平控件，自动切回持仓面板")
                    with shared_data.ctrl_rlock:
                        try:
                            # pos_tab_ctrl.set_focus()
                            pos_tab_ctrl.click_input()
                            _last_switch_pos_ts = now_ts
                        except Exception as e:
                            print_context(f"[lock_position_profit] 点击持仓标签失败：{str(e)}")
            with shared_data.dict_rlock:
                shared_data.position_data_dict.clear()
            # print("\r[lock_position_profit] 未定位到“全平”控件，返回 None，请切回到持仓面板！", flush=True, end="")
            return None, None
        result = {}
        rows_cache = {}
        for idx, (_, close_ctrl, close_rect) in enumerate(close_list, start=1):
            profit_ctrl, profit_text = _match_profit_in_row(
                close_ctrl, close_rect, text_ctrls, header_map["pnl"], header_cols
            )
            pnl_value = _parse_pnl(profit_text) if profit_text is not None else None
            if _looks_like_price(profit_text, pnl_value):
                print_context(f"[lock_position_profit] 第 {idx} 行盈亏读数疑似价位列：{profit_text}，交监控层按阈值兜底判断")
            variety_ctrl, variety_text = _match_text_in_row(
                close_ctrl, close_rect, text_ctrls, header_map["variety"]
            )
            row_all_text = _collect_row_all_text(close_ctrl, close_rect, text_ctrls)
            if variety_text and re.match(r"^[a-zA-Z]+\d{3,4}$", variety_text.strip()):
                variety_text = None
            if not variety_text:
                variety_text = _parse_variety_from_text(row_all_text)
            dir_ctrl, dir_raw = _match_text_in_row(
                close_ctrl, close_rect, text_ctrls, header_map["direction"]
            )
            direction_text = _normalize_direction(dir_raw)
            if not direction_text:
                direction_text = _normalize_direction(row_all_text)
            ts_code_text = _parse_ts_code_from_text(row_all_text) or shared_data.ts_code or ""
            row_data = {
                "close_ctrl": close_ctrl,
                "pnl": pnl_value,
                "variety": variety_text,
                "direction": direction_text,
                "ts_code": ts_code_text
            }
            result[idx] = row_data
            rows_cache[idx] = {
                "close_ctrl": close_ctrl,
                "pnl_ctrl": profit_ctrl,
                "variety_ctrl": variety_ctrl,
                "dir_ctrl": dir_ctrl,
                "variety": variety_text,
                "direction": direction_text,
                "ts_code": ts_code_text,
                "top": close_rect.top,
            }
        return result, rows_cache
    except Exception as e:
        print_context(f"[lock_position_profit] 定位全平/盈亏异常：{repr(e)}")
        return None, None

# ----------------------------------------------------------------------------
# 增量刷新缓存
# ----------------------------------------------------------------------------
def _refresh_from_cache(cache: _PosControlCache):
    with cache.lock:
        rows_snapshot = {k: dict(v) for k, v in cache.rows.items()}
        cached_count = cache.row_count
        stale_cnt = dict(cache.stale_cnt)
    result = {}
    alive = 0
    for idx, item in rows_snapshot.items():
        try:
            pnl_ctrl = item.get("pnl_ctrl")
            pnl_value = None
            if pnl_ctrl is not None:
                pnl_text = (pnl_ctrl.window_text() or "").strip()
                pnl_value = _parse_pnl(pnl_text)
                if _looks_like_price(pnl_text, pnl_value):
                    print_context(f"[lock_position_profit] 第 {idx} 行缓存盈亏控件疑似价位列：{pnl_text}，交监控层按阈值兜底判断")
            variety = item.get("variety")
            variety_ctrl = item.get("variety_ctrl")
            if variety_ctrl is not None:
                try:
                    vt = (variety_ctrl.window_text() or "").strip()
                    if vt and not re.match(r"^[a-zA-Z]+\d{3,4}$", vt):
                        variety = vt
                except Exception:
                    pass
            direction = item.get("direction")
            dir_ctrl = item.get("dir_ctrl")
            if dir_ctrl is not None:
                try:
                    dt = _normalize_direction(dir_ctrl.window_text())
                    if dt:
                        direction = dt
                except Exception:
                    pass
            ts_code = item.get("ts_code") or ""
            result[idx] = {
                "close_ctrl": item["close_ctrl"],
                "pnl": pnl_value,
                "variety": variety,
                "direction": direction,
                "ts_code": ts_code,
            }
            alive += 1
            stale_cnt[idx] = 0
        except Exception:
            stale_cnt[idx] = stale_cnt.get(idx, 0) + 1
            if stale_cnt[idx] >= STALE_LIMIT:
                print_context(f"[lock_position_profit] 第 {idx} 行控件连续 {STALE_LIMIT} 次读取失效，触发全量重扫")
                with cache.lock:
                    cache.stale_cnt = stale_cnt
                return None
            continue
    if alive == 0 or alive != cached_count:
        return None
    with cache.lock:
        cache.stale_cnt = stale_cnt
    return result

def _snapshot_position_data(result: dict) -> None:
    snapshot = {
        k: {
            "close_ctrl": v["close_ctrl"],
            "pnl": v["pnl"],
            "variety": v["variety"],
            "direction": v["direction"],
            "ts_code": v.get("ts_code")
        }
        for k, v in result.items()
    }
    with shared_data.dict_rlock:
        shared_data.position_data_dict.clear()
        shared_data.position_data_dict.update(snapshot)

# ----------------------------------------------------------------------------
# 对外主入口
# ----------------------------------------------------------------------------
def match_close_and_profit(window=None):
    if window is None:
        if shared_data is not None and hasattr(shared_data, "trade_window"):
            try:
                with shared_data.ctrl_rlock:
                    window = shared_data.trade_window
            except Exception:
                window = shared_data.trade_window
        else:
            window = None
    if window is None or not is_win_valid(window):
        print_context("[lock_position_profit] 交易主窗口无效，无法定位全平/盈亏控件，返回 None")
        return None
    cache = _POS_CACHE
    with cache.lock:
        if cache.window is not None and cache.window is not window:
            cache.reset()
        cache.window = window
        cache.round += 1
        need_rescan = (cache.row_count == 0) or (cache.round % RESCAN_INTERVAL == 0)
    if not need_rescan:
        result = _refresh_from_cache(cache)
        if result is not None:
            _snapshot_position_data(result)
            return result
    result, rows_cache = _full_scan(window)
    with cache.lock:
        if result is None:
            cache.reset()
        else:
            cache.rows = rows_cache
            cache.row_count = len(rows_cache)
            cache.stale_cnt = {k: 0 for k in rows_cache}
    if result is not None:
        _snapshot_position_data(result)
    return result

def is_lock_position():
    from public import shared_data
    print_context("[is_lock_position] 持仓结构轮询线程已启动（单仓 / 多仓判定）")
    last_state = None
    while True:
        try:
            win_data = match_close_and_profit()
            if not win_data:
                if last_state is not None:
                    print_context("[is_lock_position] 本轮未扫描到持仓行，保持当前监控状态，等待下一轮自愈")
                    last_state = None
                sleep(1)
                continue
            row_count = len(win_data)
            if row_count >= 2:
                with shared_data.ctrl_rlock:
                    shared_data.monitor_thread_flag = False
                    shared_data.monitor_multi_position_thread_flag = True
                if last_state != "multi":
                    print_context(f"[is_lock_position] 检测到 {row_count} 个持仓行（多仓/锁仓），切换至多仓监控线程")
                    last_state = "multi"
            else:
                with shared_data.ctrl_rlock:
                    shared_data.monitor_thread_flag = True
                    shared_data.monitor_multi_position_thread_flag = False
                if last_state != "single":
                    print_context(f"[is_lock_position] 检测到 1 个持仓行（单仓），切换至普通监控线程")
                    last_state = "single"
        except Exception as e:
            print_context(f"[is_lock_position] 轮询异常：{repr(e)}")
        sleep(1)

def monitor_multi_position_profit_loss():
    print_flag = True
    print_context("LockMonitorThread 多仓盈亏监控线程已启动")
    while True:
        try:
            if not shared_data.monitor_multi_position_thread_flag:
                if print_flag:
                    print_context(f"现在是单仓/无持仓状态 - 【{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}】")
                    print_flag = False
                sleep(1)
                continue
            print_flag = True
            if not shared_data.is_trade_period():
                print(f"\r【多仓监控】：未开市，等待开市 >>> "
                      f"拟交易品种：{shared_data.ts_code} 今日走势：{shared_data.direction} 止盈：{shared_data.pre_profit}  "
                      f"止损：{shared_data.pre_loss}    [{datetime.now().strftime('%H:%M:%S')}]", flush=True, end="")
                sleep(1)
                continue
            with shared_data.variables_rlock:
                pre_profit = shared_data.pre_profit
                pre_loss = shared_data.pre_loss
            ths_win_data = match_close_and_profit()
            if ths_win_data is None:
                sleep(1)
                continue
            status_parts = []
            for idx, row in ths_win_data.items():
                pnl_raw = row["pnl"]
                pnl = None
                if pnl_raw is not None:
                    try:
                        pnl = float(pnl_raw)
                    except (ValueError, TypeError):
                        pnl = None
                variety = row["variety"]
                direction = row.get("direction")
                dir_txt = direction if direction is not None else "?"
                pnl_txt = f"{pnl:.2f}" if pnl is not None else "--"
                status_parts.append(f"{variety}-{dir_txt} [{pnl_txt}]")
            status_str = " | ".join(status_parts)
            print(f"\r[{datetime.now().strftime('%H:%M:%S')}] 今日主交易品种：{shared_data.ts_code}({shared_data.direction}) "
                  f" 止盈={shared_data.pre_profit} 止损={shared_data.pre_loss}  多仓监控程序 >>> {status_str}", flush=True, end="")

            # 逐行判断：命中即平，平完一行直接结束本轮；下一轮重新扫描最新持仓，不攒候选列表、不批量平仓
            for idx, row in ths_win_data.items():
                try:
                    pnl_raw = row["pnl"]
                    close_ctrl = row["close_ctrl"]
                    variety = row["variety"]
                    direction = row.get("direction")
                    ts_code = row.get("ts_code") or ""
                    if direction is None or (isinstance(direction, str) and direction.strip() == ""):
                        print_context(f"【多仓行{idx}】方向读取异常(direction={direction})，界面控件抖动，跳过本轮判断")
                        continue
                    lots = shared_data.tscode_lots_dict.get(ts_code)
                    if lots is None and ts_code:
                        lots = shared_data.tscode_lots_dict.get(ts_code[:-4])
                    if lots is None:
                        lots = shared_data.tscode_lots_dict.get(variety, 1)
                    lots = lots or 1
                    strategy_id = shared_data.trade_menu_dict.get("rule_id", "unknow")
                    trade_period = shared_data.trade_menu_dict.get("trade_period", "")
                    total_pre_profit = pre_profit * lots
                    total_pre_loss = pre_loss * lots
                    pnl = None
                    if pnl_raw is not None:
                        try:
                            pnl = float(pnl_raw)
                        except (ValueError, TypeError):
                            pnl = None
                    close_reason = ""
                    hit = False
                    if _pnl_is_unreliable(pnl, total_pre_profit, total_pre_loss, raw_txt=pnl_raw):
                        print_context(f"【多仓行{idx}-{direction}】盈亏读数不可信：{pnl_raw}，"
                                      f"止盈总额{total_pre_profit:.2f} / 止损总额{total_pre_loss:.2f}，按配置阈值兜底平仓")
                        if pre_profit > 0:
                            pnl = total_pre_profit
                            close_reason = (f"【多仓行{idx}-{direction}】读数异常兜底止盈平仓，单手目标{pre_profit:.2f}，"
                                            f"{lots}手合计目标{total_pre_profit:.2f}\n（盈亏读数不可信，按配置止盈值兜底）")
                            hit = True
                        elif pre_loss < 0:
                            pnl = total_pre_loss
                            close_reason = (f"【多仓行{idx}-{direction}】读数异常兜底止损平仓，单手目标{pre_loss:.2f}，"
                                            f"{lots}手合计目标{total_pre_loss:.2f}\n（盈亏读数不可信，按配置止损值兜底）")
                            hit = True
                        else:
                            print_context(f"【多仓行{idx}】读数不可信且未配置止盈/止损阈值，无法兜底，本轮跳过")
                    elif pre_profit > 0 and pnl >= total_pre_profit - 0.02:
                        close_reason = f"【多仓行{idx}-{direction}】止盈平仓，单手目标{pre_profit:.2f}，{lots}手合计目标{total_pre_profit:.2f}\n当前浮动盈利：{pnl:.2f}元"
                        hit = True
                    elif pre_loss < 0 and pnl <= total_pre_loss + 0.02:
                        close_reason = f"【多仓行{idx}-{direction}】止损平仓，单手目标{pre_loss:.2f}，{lots}手合计目标{total_pre_loss:.2f}\n当前浮动亏损：{pnl:.2f}元"
                        hit = True

                    if not hit:
                        continue

                    # 命中本行：点击前快照当前全平控件个数，供成交确认对比（本行成交后个数应减少 1）
                    try:
                        before_data = match_close_and_profit()
                        before_count = len(before_data) if before_data else 0
                    except Exception:
                        before_count = 0
                    with shared_data.ctrl_rlock:
                        trade_win = getattr(shared_data, "trade_window", None)
                        if trade_win is not None:
                            try:
                                trade_win.maximize()
                                trade_win.set_focus()
                                sleep(0.5)
                            except Exception as focus_err:
                                print_context(f"多仓监控窗口前置/聚焦异常：{str(focus_err)}")
                        try:
                            close_ctrl.set_focus()
                        except Exception:
                            pass
                        close_ctrl.click_input()
                    print_context(f"多仓监控触发平仓：{close_reason}")
                    # ========== 成交确认内循环：等待本行控件消失（个数减少），最长 20 秒；期间不记录、不推送 ==========
                    ok = _wait_close_confirmed(before_count)

                    fut_info = get_future_info(ts_code or variety, 0)
                    per_lot_two_way_fee = fut_info.get('fee', 0) * 2 if fut_info else 0
                    total_fee = per_lot_two_way_fee * lots
                    net_profit = pnl - total_fee
                    ut = getattr(shared_data, "user_type", 0)
                    append_close_record(user_type=ut, pnl=pnl, ts_code=ts_code or variety, strategy_id=strategy_id,
                                        trade_period=trade_period)
                    # 多仓：只重置临时 YAML 参数，不设置 valid_time 冷却；剩余持仓满足条件仍可继续平仓
                    reset_temp_params_in_yaml(ts_code or variety)
                    stat = get_today_trade_stat()
                    sim_cnt, sim_pnl = stat["sim_user"]
                    real_cnt, real_pnl = stat["real_user"]
                    status_text = "✅成交确认成功" if ok else "⚠️20s超时，未识别持仓消失"
                    full_msg = (
                        f"{close_reason}\n{status_text}\n"
                        f"本次平仓手数：{lots}手\n"
                        f"市值盈亏（涨跌差价）：{pnl:.2f}元\n"
                        f"本次双边手续费：{total_fee:.2f}元\n"
                        f"✅纯利润：{net_profit:.2f}元\n"
                        f"------------ 今日平仓汇总 ------------\n"
                        f"【模拟账户】平仓次数：{sim_cnt}，累计毛盈亏：{sim_pnl:.2f}\n"
                        f"【实盘账户】平仓次数：{real_cnt}，累计毛盈亏：{real_pnl:.2f}元"
                    )
                    send_msg(f"【多仓监控】自动平仓成功 - 品种：{variety or ts_code}\n{full_msg}")
                    # 平完这一行，本轮收工，跳出行循环；剩余持仓交下一轮轮询重新扫描判断
                    break
                except Exception as row_err:
                    print_context(f"多仓单行读取异常，跳过该行：{str(row_err)}")
                    continue
            sleep(1)
        except Exception as top_err:
            err_msg = f"【多仓监控顶层异常】{str(top_err)}"
            print_context(err_msg)
            sleep(1)
            continue

def close_single_position(window=None) -> bool:
    print(f"\r交易品种与窗口正在显示的品种代码不符，程序不能正确读取正在交易品种的盈亏，正在调用特殊方法监控交易状态！",
          flush=True, end="")
    ths_win_data = match_close_and_profit(window)
    if not ths_win_data:
        return False
    if len(ths_win_data) != 1:
        return False
    row = next(iter(ths_win_data.values()))
    close_ctrl = row.get("close_ctrl")
    pnl_raw = row.get("pnl")
    variety = row.get("variety")
    direction = row.get("direction")
    ts_code = (row.get("ts_code")
               or shared_data.trade_menu_dict.get("ts_code")
               or shared_data.trade_menu_dict.get("产品代码")
               or shared_data.ts_code or "")
    if close_ctrl is None:
        print_context("[close_single_position] 单条持仓缺少平仓控件，跳过")
        return False
    with shared_data.variables_rlock:
        pre_profit = shared_data.pre_profit
        pre_loss = shared_data.pre_loss
    lots = shared_data.tscode_lots_dict.get(ts_code)
    if lots is None and ts_code:
        lots = shared_data.tscode_lots_dict.get(ts_code[:-4])
    if lots is None:
        lots = shared_data.tscode_lots_dict.get(variety, 1)
    lots = lots or 1
    strategy_id = shared_data.trade_menu_dict.get("rule_id", "unknow")
    trade_period = shared_data.trade_menu_dict.get("trade_period", "")
    total_pre_profit = pre_profit * lots
    total_pre_loss = pre_loss * lots
    pnl = None
    if pnl_raw is not None:
        try:
            pnl = float(pnl_raw)
        except (ValueError, TypeError):
            pnl = None
    pnl_show = f"{pnl:.2f}" if pnl is not None else "--"
    print(
        f"\r[close_single_position] 单仓巡检：品种={variety} 代码={ts_code} 方向={direction} "
        f"手数={lots} 当前浮动盈亏={pnl_show} | 止盈阈值={total_pre_profit:.2f} 止损阈值={total_pre_loss:.2f}"
        , flush=True, end="")
    close_reason = ""
    hit = False
    if _pnl_is_unreliable(pnl, total_pre_profit, total_pre_loss, raw_txt=pnl_raw):
        print_context(f"[close_single_position] 盈亏读数不可信：{pnl_raw}，"
                      f"止盈总额{total_pre_profit:.2f} / 止损总额{total_pre_loss:.2f}，按配置阈值兜底平仓")
        if pre_profit > 0:
            pnl = total_pre_profit
            close_reason = (f"【单仓-{direction}】读数异常兜底止盈平仓，单手目标{pre_profit:.2f}，"
                            f"{lots}手合计目标{total_pre_profit:.2f}\n（盈亏读数不可信，按配置止盈值兜底）")
            hit = True
        elif pre_loss < 0:
            pnl = total_pre_loss
            close_reason = (f"【单仓-{direction}】读数异常兜底止损平仓，单手目标{pre_loss:.2f}，"
                            f"{lots}手合计目标{total_pre_loss:.2f}\n（盈亏读数不可信，按配置止损值兜底）")
            hit = True
        else:
            print_context("[close_single_position] 读数不可信且未配置止盈/止损阈值，无法兜底，本轮跳过")
            return False
    elif pre_profit > 0 and pnl >= total_pre_profit - 0.02:
        close_reason = (f"【单仓-{direction}】止盈平仓，单手目标{pre_profit:.2f}，"
                        f"{lots}手合计目标{total_pre_profit:.2f}\n当前浮动盈利：{pnl:.2f}元")
        hit = True
    elif pre_loss < 0 and pnl <= total_pre_loss + 0.02:
        close_reason = (f"【单仓-{direction}】止损平仓，单手目标{pre_loss:.2f}，"
                        f"{lots}手合计目标{total_pre_loss:.2f}\n当前浮动亏损：{pnl:.2f}元")
        hit = True
    if not hit:
        return False
    try:
        # 单仓已校验恰好 1 行，成交后期望全平控件个数变为 0
        before_count = len(ths_win_data)
        with shared_data.ctrl_rlock:
            shared_data.trade_window.maximize()
            shared_data.trade_window.set_focus()
            sleep(0.5)
            close_ctrl.click_input()

        # =========【重点：自动平仓点击立刻设置冷却】=========
        with shared_data.variables_rlock:
            shared_data.valid_time = datetime.now() + timedelta(minutes=shared_data.valid_trade_interval)
            print_context(f"【自动平仓点击，立即设置冷却】下次交易有效时间起点：{shared_data.valid_time}")
        # ==================================================

        ok = _wait_close_confirmed(before_count)
        print_context(f"close_single_position 触发平仓：{close_reason}")
        fut_info = get_future_info(ts_code or variety, 0) if (ts_code or variety) else None
        per_lot_two_way_fee = (fut_info.get('fee', 0) * 2) if fut_info else 0
        total_fee = per_lot_two_way_fee * lots
        net_profit = pnl - total_fee

        status_text = "✅成交确认成功" if ok else "⚠️20s超时，未识别持仓消失"
        if ok:
            reset_temp_params_in_yaml(ts_code or variety)

        ut = getattr(shared_data, "user_type", 0)
        append_close_record(user_type=ut, pnl=pnl, ts_code=ts_code or variety,
                            strategy_id=strategy_id, trade_period=trade_period)
        stat = get_today_trade_stat()
        sim_cnt, sim_pnl = stat["sim_user"]
        real_cnt, real_pnl = stat["real_user"]
        full_msg = (
            f"{close_reason}\n{status_text}\n"
            f"本次平仓手数：{lots}手\n"
            f"市值盈亏（涨跌差价）：{pnl:.2f}元\n"
            f"本次双边手续费：{total_fee:.2f}元\n"
            f"✅纯利润：{net_profit:.2f}元\n"
            f"------------ 今日平仓汇总 ------------\n"
            f"【模拟账户】平仓次数：{sim_cnt}，累计毛盈亏：{sim_pnl:.2f}元\n"
            f"【实盘账户】平仓次数：{real_cnt}，累计毛盈亏：{real_pnl:.2f}元"
        )
        send_msg(f"【单仓监控】自动平仓成功 - 品种：{variety or ts_code}\n{full_msg}")
        return True
    except Exception as e:
        err_msg = f"【单仓平仓异常】{str(e)}"
        print_context(err_msg)
        return False


if __name__ == "__main__":
    local_control()
    res = match_close_and_profit()
    print("匹配结果：", res)
