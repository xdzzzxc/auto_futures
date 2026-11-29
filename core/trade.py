import os
import pandas as pd
import threading
from time import sleep
from datetime import datetime, timedelta
from data.get_quote import get_open_price
from data.db_price import read_db, batch_write_price
from public.jiaoyisuo import get_future_info
from public import shared_data
from public.print_context import print_context
from public.shared_data import (click_position_ctrl,
                                is_trade_status,
                                is_trade_period,
                                is_cooling,
                                variables_rlock,
                                dict_rlock,
                                set_lots,
                                trade_window,
                                ths_common_control,
                                simulate_input)
from tools.connect_ths import set_loss_profit
import ast
from core.monitor import auto_trade
import signal
from audio.play_alert import *
from ruamel.yaml import YAML, YAMLError
from core.private import get_user_today_trade_stat
import traceback
from pathlib import Path
import pprint

yaml = YAML()
yaml.preserve_quotes = True
yaml.indent(mapping=2, sequence=4, offset=2)

# 当某个变量无需通过eval计算时就加入到此数组中
GLOBAL_NO_EVAL_KEYS = {
    "priority",
    "enable",
    "comment",
    "trade_direction",
    "pre_profit",
    "pre_loss",
}

_NO_EVAL = {}

trans_map = {
    "tscode": "ts_code",
    "日期": "trade_datetime",
    "今日开盘价": "today_open",
    "昨日结算价": "pre_settle_hist",
    '前日结算价': "pre_settle_hist",
    "昨日收盘价": "pre_close",
    "交易费": "trade_fee",
    "夜市": "night_trading",
    "盈亏系数": "coefficient",
    "大盘走势": "market_trend",
    "历史压力位": "history_resistance",
    "历史支撑位": "history_support",
    "历史最大振幅": "history_max_amp",
    "历史平均振幅": "history_avg_amp",
    "历史最小振幅": "history_min_amp",
    "历史最大高开差": "history_max_high_open",
    "历史最小高开差": "history_min_high_open",
    "历史平均高开差": "history_avg_high_open",
    "历史最大低开差": "history_max_low_open",
    "历史最小低开差": "history_min_low_open",
    "历史平均低开差": "history_avg_low_open",
    "历史标准差": "history_std_dev",
    "历史稳定性": "history_stability",
    "历史收盘价差": "history_close_diff",
    "历史走势": "history_trend",
    "稳定振幅下限": "stable_amp_low",
    "稳定振幅上限": "stable_amp_high",
    "历史振幅标准差": "history_amp_std",
    "今日最高价": "today_high",
    "今日最低价": "today_low",
    "总记录数": "total_rows",
    "窗口记录数": "ticks_per_window",
    "首单交易价": "today_open",
    "最新价": "last_price",
    "交易价": "trade_price",
    "交易日走势": "day_trend",
    "最新K线走势": "latest_k_trend",
    "交易日价差": "day_price_diff",
    "最新K线价差": "latest_k_diff",
    "交易日振幅": "day_amplitude",
    "第一位高值价": "above1_price",
    "第二位高值价": "above2_price",
    "第一位低值价": "below1_price",
    "第二位低值价": "below2_price",
    "交易所": "exchange",
    "期货代码": "ths_tscode",
    "K线时长": "k_minutes",
    "手数": "lots",
    "获取价格频率": "get_price_interval",
    "小时": "hour",
    "分钟": "minute",
    "今日最大高开差": "today_max_high_open",
    "今日平均高开差": "today_avg_high_open",
    "今日最大低开差": "today_max_low_open",
    "今日平均低开差": "today_avg_low_open",
    "中盘开盘数据统计": "middle_session_from_open",
    "中盘中位数": "median_price",
    "中盘中位数据统计": "middle_session_from_median",
    "交易状态": "is_trade_status",
    "冷却期": "is_cooling"
}

# 创建eval()函数命名空间
BASE_EVAL_TPL = {
    "__builtins__": {"abs": abs, "min": min, "max": max, "len": len, "int": int, "map": map, "any": any,
                     "all": all, "round": round},
}

# ===================== 交易次数统计模块【完整重构，区分user_type 0模拟 /1实盘】 =====================
_counter_lock = threading.Lock()


def is_user_reach_max_limit(user_type: int) -> tuple[bool, int, int]:
    """
    判断当前用户是否到达今日平仓上限
    return (是否超限,今日计数,最大允许次数)
    """
    today_cnt, max_cnt = get_user_today_trade_stat(user_type)
    return today_cnt >= max_cnt, today_cnt, max_cnt

# =========================================================================================
stop_flag = False


def sig_handler(signum, frame):
    global stop_flag
    stop_flag = True


signal.signal(signal.SIGINT, sig_handler)
signal.signal(signal.SIGTERM, sig_handler)

# ===================== 策略文件路径：按品种前缀隔离，兜底全局 cfg_pool.yaml =====================
# 获取trade.py脚本所在目录
_BASE_DIR = get_data_cache_dir(folder=1)
YAML_DIR = os.path.join(_BASE_DIR, "yaml")
# 兜底全局策略文件：品种独立策略文件不存在时回退使用
FALLBACK_CFG_PATH = os.path.join(YAML_DIR, "cfg_pool.yaml")


def get_variety_prefix(ts_code: str) -> str:
    """
    从期货合约代码提取品种前缀（小写），用于匹配策略文件
    c2701 -> c ; m2701 -> m ; ma2701 -> ma ; fg2701 -> fg ; jd2701 -> jd
    """
    if not ts_code:
        return ""
    ts = str(ts_code).strip().lower()
    for idx, char in enumerate(ts):
        if char.isdigit():
            return ts[:idx]
    return ts


def get_variety_cfg_path(ts_code: str) -> str:
    """按品种前缀生成独立策略文件路径：c2701 -> yaml/c_cfg_pool.yaml"""
    prefix = get_variety_prefix(ts_code)
    return os.path.join(YAML_DIR, f"{prefix}_cfg_pool.yaml")


def get_effective_cfg_path(ts_code: str) -> str:
    """
    优先品种独立策略文件；不存在则回退兜底全局 cfg_pool.yaml
    """
    var_path = get_variety_cfg_path(ts_code)
    if os.path.exists(var_path):
        return var_path
    return FALLBACK_CFG_PATH


# 惰性初始化，不在import阶段加载
# 缓存按【文件路径】隔离：config_pool[path] = 策略dict；_last_cfg_mtime[path] = 文件修改时间
config_pool: dict[str, dict | None] = {}
_last_cfg_mtime: dict[str, float] = {}

print_context(f"本项目策略文件目录：{YAML_DIR}")


def reset_temp_params_in_yaml(ts_code: str):
    """
    重置当前品种对应yaml中的临时止盈止损与切换合约参数。
    入参为合约代码，自动定位该品种独立策略文件（不存在则回退全局 cfg_pool.yaml）。
    """
    if not ts_code:
        print_context("[reset_temp_params_in_yaml] ❌ ts_code为空，跳过重置yaml临时参数！")
        return

    yaml_path = get_effective_cfg_path(ts_code)
    try:
        p = Path(yaml_path).resolve()
        print_context(f"📂 当前操作的yaml绝对路径：{p}")
        print_context(f"📄 文件是否存在：{p.exists()}")

        # 单独读盘，独立对象，不和全局config_pool共享引用
        with open(yaml_path, "r", encoding="utf-8") as f:
            cfg = yaml.load(f) or {}
        # 隔离：深拷贝，防止这个cfg污染全局缓存
        import copy
        cfg = copy.deepcopy(dict(cfg))

        print_context(f"🔍读取到的temp_params原值：{cfg.get('temp_params')}")

        # 保证temp_params一定是字典
        if "temp_params" not in cfg or not isinstance(cfg["temp_params"], dict):
            cfg["temp_params"] = {}

        # 重置：临时止盈止损置空；冷却时间恢复默认5
        cfg["temp_params"]["temp_profit"] = None
        cfg["temp_params"]["temp_loss"] = None
        # 注意：trading_future_code 必须写在 temp_params 块内，与 sync_temp_params 的读取路径保持一致
        cfg["temp_params"]["trading_future_code"] = ts_code or shared_data.ts_code
        # cfg["temp_params"]["valid_trade_interval"] = 5  # 这里不能写回，因为我临时设置的目的就是在后阶段改变冷却时间间隔的

        with open(yaml_path, "w", encoding="utf-8") as f:
            yaml.dump(cfg, f)

        # 写入后校验
        with open(yaml_path, "r", encoding="utf-8") as f:
            check_cfg = yaml.load(f) or {}
        print_context(f"✅写入后校验 temp_params：{check_cfg.get('temp_params')}")
    except Exception as e:
        print_context(f"❌重置yaml temp_params失败: {str(e)}")


def sync_temp_params(new_pool: dict):
    """
    热加载完成后同步临时止盈止损等参数
    temp_profit / temp_loss：仅【有持仓】并且参数不为null时，更新shared_data.pre_profit/pre_loss
    valid_trade_interval：无论有无持仓，参数不为null就更新shared_data.valid_trade_interval
    temp_lots：当日合约临时手数，写入tscode_lots_dict，不改动default_lots_dict基准模板
    """
    temp_params = new_pool.get("temp_params", {})
    temp_profit = temp_params.get("temp_profit")
    temp_loss = temp_params.get("temp_loss")
    temp_valid_trade_interval = temp_params.get("valid_trade_interval")
    temp_lots_raw = temp_params.get("temp_lots")
    temp_hold_value = temp_params.get("temp_hold_value", 0)
    temp_direction = temp_params.get("temp_direction", "")
    temp_get_price_interval = temp_params.get("temp_get_price_interval")
    trading_future_code = temp_params.get("trading_future_code", None)
    print_context(f"[DEBUG] temp_params raw dict: {temp_params}")
    print_context(f"[DEBUG] temp_lots_raw = {temp_lots_raw}, type={type(temp_lots_raw)}")
    # 1. 切换合约
    if trading_future_code:
        with variables_rlock:
            shared_data.ts_code = trading_future_code
        print_context(f"✅量化拟交易期货品种 >>> {shared_data.ts_code}")

    # 2. 临时手数 temp_lots（核心：只更新tscode_lots_dict，不碰default_lots_dict）
    lot_val = None
    if temp_lots_raw is not None:
        try:
            lot_val = int(temp_lots_raw)
            if 1 <= lot_val <= 10:
                with dict_rlock:
                    shared_data.tscode_lots_dict[shared_data.ts_code] = lot_val

                with variables_rlock:
                    shared_data.lot_size = lot_val
                print_context(f"✅[临时参数热更新] [{shared_data.ts_code}]交易手数变更为：{lot_val}手")
                # 新增：自动刷新UI手数框（控件未定位/异常时仅告警，不中断后续临时参数同步）
                try:
                    set_lots()
                except Exception as ui_err:
                    print_context(f"⚠️[临时参数] UI手数框刷新失败：{ui_err}，仅内存生效")
            else:
                print_context(f"❌[临时参数] temp_lots={lot_val} 超出范围(1~10)，跳过")
        except (ValueError, TypeError):
            print_context(f"❌[临时参数] temp_lots 数值解析失败: {temp_lots_raw}")

    # 3. 价格拉取频率
    if temp_get_price_interval is not None:
        try:
            val = float(temp_get_price_interval)
            with variables_rlock:
                shared_data.get_price_interval = val
            print_context(f"✅[临时参数热更新] 获取交易品种实时价格频率已变更为：{val}")
        except (ValueError, TypeError):
            print_context(f"❌[临时参数] temp_get_price_interval 解析失败: {temp_get_price_interval}")

    # 4. 大盘方向 temp_direction

    if temp_direction:
        with variables_rlock:
            shared_data.direction = temp_direction
        print_context(f"✅[临时参数热更新] [{shared_data.ts_code}]大盘走势已变更为：{temp_direction}")
    else:
        print_context(f"[{shared_data.ts_code}]今日交易大盘方向（已选，未变更）：{shared_data.direction}")

    # 5. 保本差值 temp_hold_value
    if temp_hold_value is not None and float(temp_hold_value) > 1:
        try:
            hv = int(temp_hold_value)
            with variables_rlock:
                shared_data.hold_value = hv
            print_context(f"✅[临时参数热更新] [{shared_data.ts_code}]交易保本差值临时修改为：{hv},只能在下次交易时生效！")
        except (ValueError, TypeError):
            print_context(f"❌[临时参数] temp_hold_value 解析失败: {temp_hold_value}")

    # 6. 冷却期 valid_trade_interval
    if temp_valid_trade_interval is not None:
        try:
            val = float(temp_valid_trade_interval)
            with variables_rlock:
                shared_data.valid_trade_interval = val
            print_context(f"✅[临时参数热更新] valid_trade_interval 更新为 {val}分钟 - (交易冷却期)")
        except (ValueError, TypeError):
            print_context(f"❌[临时参数] temp_valid_trade_interval 数值解析失败: {temp_valid_trade_interval}")

    # 7. 临时止盈止损（注意：lot_val 优先用校验后的合法手数）
    use_lots = lot_val if lot_val is not None else shared_data.tscode_lots_dict.get(shared_data.ts_code, 1)
    if temp_profit is not None:
        try:
            tp_val = float(temp_profit) * use_lots
            with variables_rlock:
                shared_data.pre_profit = tp_val
                shared_data.trade_menu_dict["pre_profit"] = tp_val
            print_context(f"✅[临时参数热更新] [{use_lots}手{shared_data.ts_code}] pre_profit 更新为 {tp_val:.2f}")
        except (ValueError, TypeError):
            print_context(f"❌[临时参数] temp_profit 数值解析失败: {temp_profit}")
    # else:
    #
    #     with variables_rlock:
    #         shared_data.pre_profit = 0
    #     print_context(f"✅[临时参数热更新] [{use_lots}手{shared_data.ts_code}] pre_profit 更新为 {0:.2f}")

    if temp_loss is not None:
        try:
            tl_val = float(temp_loss) * use_lots
            with variables_rlock:
                shared_data.pre_loss = tl_val
                shared_data.trade_menu_dict["pre_loss"] = tl_val
            print_context(f"✅[临时参数热更新] [{use_lots}手{shared_data.ts_code}] pre_loss 更新为 {tl_val:.2f}")
        except (ValueError, TypeError):
            print_context(f"❌[临时参数] temp_loss 数值解析失败: {temp_loss}")
    # else:
    #     with variables_rlock:
    #         shared_data.pre_loss = 0
    #     print_context(f"✅[临时参数热更新] [{use_lots}手{shared_data.ts_code}] pre_loss 更新为 {0:.2f}")


def load_config_pool(yaml_path: str):
    try:
        with open(yaml_path, "r", encoding="utf-8") as f:
            pool_data = yaml.load(f)
        # 关键修复：转普通dict，切断ruamel CommentedMap引用污染
        if pool_data is not None:
            import copy
            pool_data = copy.deepcopy(dict(pool_data))
        return pool_data
    except YAMLError as e:
        sound_warning()
        print_context(f"❌ YAML解析语法错误：{e}")
        return None
    except Exception as e:
        sound_warning()
        print_context(f"❌ load_config_pool加载异常：{e}")
        return None



def reload_config_pool(yaml_path: str) -> dict | None:
    """热重载指定yaml策略，缓存按文件路径隔离；加载失败保留旧策略"""
    global config_pool, _last_cfg_mtime
    new_pool = load_config_pool(yaml_path)
    # 只有加载不为空才更新全局池与时间戳；加载失败保留旧策略
    if new_pool:
        config_pool[yaml_path] = new_pool
        _last_cfg_mtime[yaml_path] = os.stat(yaml_path).st_mtime
        # =====新增：热加载成功后同步临时参数=====
        sync_temp_params(new_pool)
    return new_pool


def wait_position_filled(target_ts_code: str, max_wait_sec=60, poll_interval=1.0) -> bool:
    """
    等待报单真实成交，轮询持仓列表检测目标合约
    :param target_ts_code: 合约代码，例 MA2611
    :param max_wait_sec: 最大等待撮合秒数
    :param poll_interval: 轮询间隔秒
    :return True=检测到持仓；False=超时未成交
    """
    import time
    start = time.time()
    print_context(f"开始等待[{target_ts_code}]成交，最大等待{max_wait_sec}秒……")
    while time.time() - start < max_wait_sec:
        try:
            pos_list = click_position()
            pos_codes = [item.get("ts_code", "").upper() for item in pos_list]
            if target_ts_code.upper() in pos_codes:
                print_context(f"✅检测到持仓[{target_ts_code}]，报单已经成交，继续设置云止损止盈")
                return True
        except Exception as e:
            print_context(f"读取持仓异常继续轮询: {str(e)}")
        time.sleep(poll_interval)
    print_context(f"❌等待[{target_ts_code}]成交超时{max_wait_sec}秒，未检测到持仓，放弃设置云止损止盈保本单")
    return False


def extract_expr_vars(expr_str: str):
    """提取eval表达式中的变量名，忽略字面量字符串"""
    try:
        tree = ast.parse(expr_str, mode="eval")
        vars_set = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                vars_set.add(node.id)
        return sorted(vars_set)
    except Exception:
        return []


def get_db_data(ts_code, k_minutes=None):
    k_minutes = shared_data.k_minutes if k_minutes is None else k_minutes
    ticks_per_window = int(k_minutes * 60 / shared_data.get_price_interval)
    ts_code = ts_code if ts_code is not None else shared_data.ts_code
    df = None
    # 下面的循环是为了防止还未获取足够（至少5条）ticks价格导致程序出错！
    max_retries = 5
    counts = 0
    while counts <= max_retries:
        try:
            df = read_db(full_ts_code=ts_code)
        except Exception as e:
            print(f"\r[{ts_code}]读取数据库异常: {str(e)}", flush=True)
            df = None

        # 判断是否满足数据条件
        if df is not None and not df.empty and len(df) >= 5:
            print_context(f"读取到 [{ts_code}] 实时价格记录共 {len(df)} 条！")
            break

        current_len = len(df) if df is not None else 0
        if counts % (max_retries * shared_data.get_price_interval) == 0:
            print(f"\r[{ts_code}]等待tick数据，目前已采集即时价格数：{current_len}条。", flush=True)
        sleep(shared_data.get_price_interval)
        counts += 1

    if df is None or df.empty:
        print(f"暂时没有对应品种[{ts_code}]的今日交易数据！")
        return None

    total_rows = len(df)
    max_today_price = df["price"].max()
    min_today_price = df["price"].min()
    today_amplitude = max_today_price - min_today_price
    last_price = df.iloc[0]["price"]
    long_direction = None
    short_direction = None
    if not shared_data.open_price or shared_data.open_price.get(ts_code) is None:  # 确保切换合约后获取开盘价等信息
        ts_code = shared_data.ts_code
        get_open_price(ts_code)
        open_first_price = shared_data.open_price[ts_code]["今日开盘价"]
    else:
        open_first_price = shared_data.open_price[ts_code]["今日开盘价"]
    try:
        open_first_price = float(open_first_price)
    except (TypeError, ValueError):
        print_context(f"[{ts_code}]开盘价数据异常，无法转为数值：{open_first_price}")
        return None
    if total_rows <= ticks_per_window:
        short_window_start_price = last_price
    else:
        short_window_df = df.head(ticks_per_window)
        short_window_start_price = short_window_df.iloc[-1]["price"]

    long_price_diff = last_price - open_first_price
    short_price_diff = last_price - short_window_start_price

    if long_price_diff > 0:
        long_direction = "rise"
    elif long_price_diff < 0:
        long_direction = "fall"
    else:
        long_direction = "sideways"

    if short_price_diff > 0:
        short_direction = "rise"
    elif short_price_diff < 0:
        short_direction = "fall"
    else:
        short_direction = "sideways"
    # ============新增：统计price出现最多前4个价格与次数============
    price_vc = df["price"].value_counts()

    # 筛选大于开盘价，取频次最高2个
    above_open = price_vc[price_vc.index > open_first_price].head(2)
    # 筛选小于开盘价，取频次最高2个
    below_open = price_vc[price_vc.index < open_first_price].head(2)

    # 赋值，不足则None
    # 高于开盘价前2
    above1_price = above_open.index[0] if len(above_open) >= 1 else None
    above1_cnt = int(above_open.iloc[0]) if len(above_open) >= 1 else None

    above2_price = above_open.index[1] if len(above_open) >= 2 else None
    above2_cnt = int(above_open.iloc[1]) if len(above_open) >= 2 else None

    # 低于开盘价前2
    below1_price = below_open.index[0] if len(below_open) >= 1 else None
    below1_cnt = int(below_open.iloc[0]) if len(below_open) >= 1 else None

    below2_price = below_open.index[1] if len(below_open) >= 2 else None
    below2_cnt = int(below_open.iloc[1]) if len(below_open) >= 2 else None
    print("\n")
    print_context(f"高于开盘价的前两个价位：{above1_price} {above2_price}\n低于开盘价的前两个价位：{below1_price} {below2_price}")
    # ===========================统计今日高开与低开数据=============================== #
    if total_rows >= 90 * (60 / shared_data.get_price_interval):  # 开盘2小时后的数据统计
        high_diff = df["price"] - open_first_price  # 高于开盘价时为正
        low_diff = open_first_price - df["price"]  # 低于开盘价时为正

        above_mask = df["price"] > open_first_price
        below_mask = df["price"] < open_first_price

        if above_mask.any():
            today_max_high_open = round(high_diff[above_mask].max(), 2)
            today_avg_high_open = round(high_diff[above_mask].mean(), 2)
        else:
            today_max_high_open = None
            today_avg_high_open = None

        if below_mask.any():
            today_max_low_open = round(low_diff[below_mask].max(), 2)
            today_avg_low_open = round(low_diff[below_mask].mean(), 2)
        else:
            today_max_low_open = None
            today_avg_low_open = None
    else:
        today_max_high_open = None
        today_avg_high_open = None
        today_max_low_open = None
        today_avg_low_open = None
    # print(df)
        # ======================【新增局部函数：10:00之后行情统计】======================
    def calc_after_10am_stats(data_df, base_price, stime="10:00:00"):
        """
        筛选10:00:00之后tick，统计高于/低于基准价的数量、占比、走势
        返回dict: cnt_above, cnt_below, cnt_eq, total, pct_above, pct_below, direction
        """

        # 筛选10点之后数据，time列支持datetime类型
        # data_df["dt"] = pd.to_datetime(data_df["dt"])
        after_10_df = data_df[data_df["dt"].dt.time >= pd.to_datetime("10:00:00").time()].copy()
        print_context(f"10:00:00以后价格表：\n{after_10_df}")
        if after_10_df.empty:
            return {
                "cnt_above": None, "cnt_below": None, "cnt_eq": None, "total": 0,
                "pct_above": None, "pct_below": None, "direction": None
            }
        cnt_above = int((after_10_df["price"] > base_price).sum())  # 高于开盘价的价格数值数目
        cnt_below = int((after_10_df["price"] < base_price).sum())
        cnt_eq = int((after_10_df["price"] == base_price).sum())
        total = len(after_10_df)
        pct_above = round(cnt_above / total, 3)
        pct_below = round(cnt_below / total, 3)

        # 占比阈值：差值>0.05判定方向，否则震荡；可自行调这个阈值
        diff = pct_above - pct_below
        if diff > 0.05:
            direction = "rise"
        elif diff < -0.05:
            direction = "fall"
        else:
            direction = "sideways"
        return {
            "cnt_above": cnt_above,
            "cnt_below": cnt_below,
            "cnt_eq": cnt_eq,
            "total": total,
            "pct_above": pct_above,
            "pct_below": pct_below,
            "direction": direction
        }

    # 调用局部函数：基准=开盘价
    middle_session_from_open = calc_after_10am_stats(df, open_first_price)
    # print_context(f'stats_open_base数据展示：\n{middle_session_from_open}')
    # 获取10点后价格中位数
    after_10_df = df[df["dt"] >= "10:00:00"].copy()
    median_price = round(after_10_df["price"].median(), 2) if not after_10_df.empty else None
    print_context(f"10:00:00以后中位数：{median_price}")
    # 调用局部函数：基准=10点后中位数
    middle_session_from_median = calc_after_10am_stats(df, median_price)
    print_context(f"stats_median_base数据展示：\n{middle_session_from_median}")

    return {
        "总记录数": total_rows,
        "窗口记录数": ticks_per_window,
        "今日最高价": max_today_price,
        "今日最低价": min_today_price,
        "首单交易价": open_first_price,  # 今日开盘价
        "今日最大高开差": today_max_high_open,
        "今日平均高开差": today_avg_high_open,
        "今日最大低开差": today_max_low_open,
        "今日平均低开差": today_avg_low_open,
        "最新价": last_price,
        "交易日走势": long_direction,
        "最新K线走势": short_direction,
        "交易日价差": long_price_diff,
        "最新K线价差": short_price_diff,
        "交易日振幅": today_amplitude,
        "第一位高值价": above1_price,
        "第二位高值价": above2_price,
        "第一位低值价": below1_price,
        "第二位低值价": below2_price,
        "中盘开盘数据统计": middle_session_from_open,
        "中盘中位数": median_price,
        "中盘中位数据统计": middle_session_from_median
    }


def rename_dict_keys(src_dict, mapping=None):
    if mapping is None:
        mapping = trans_map
    new_dict = {}
    # 每一条：先写中文原key，紧跟着写英文别名，实现成对相邻
    for old_key, val in src_dict.items():
        new_dict[old_key] = val
        if old_key in mapping:
            eng_key = mapping[old_key]
            new_dict[eng_key] = val
    return new_dict


def get_market_ctx(ts_code=None):
    market_ctx = {}
    ui_read_code = None
    try:
        with shared_data.variables_rlock:
            ctrl_list = shared_data.ths_common_control.get("期货代码", [])
            if len(ctrl_list) > 0:
                ths_tscode = ctrl_list[0].window_text()
                ths_tscode = ths_tscode.strip().lower()
                if ths_tscode:
                    ui_read_code = ths_tscode
    except Exception as e:
        print_context(f"UI读取【期货代码】控件失败：{str(e)}")

    # 优先级：UI有效读取 > 入参ts_code > shared_data.ts_code
    if ui_read_code is not None:
        actual_code = ui_read_code
        print_context(f"正在获取期货品种[{actual_code}]的交易参考数据 - 品种交易来源：同花顺交易即时窗口")
    else:
        fallback_code = (ts_code if ts_code is not None else shared_data.default_tscode)
        if fallback_code is None:
            raise RuntimeError("ts_code is None，无法解析交易品种")
        actual_code = fallback_code.strip().lower()
        print_context(
            f"UI读取无有效合约，正在获取期货品种[{actual_code}]的交易参考数据 - 品种交易来源：shared_data.ts_code")

    market_ctx["期货代码"] = actual_code
    if shared_data.history_data_analysis is None or actual_code not in shared_data.history_data_analysis:
        from data.data_from_sina import fetch_future_data
        history_data, _ = fetch_future_data(actual_code)
    else:
        history_data = shared_data.history_data_analysis
    market_ctx.update(history_data)

    # -------- 重点：中文key全部保留，追加英文别名key --------
    market_ctx = rename_dict_keys(market_ctx, trans_map)

    # ========== 【新增】每轮策略分析前，强制把内存缓冲的最新tick立刻写db ==========
    try:
        with shared_data.buffer_lock:
            flush_batch = shared_data.price_buffer.copy()
            shared_data.price_buffer.clear()
        if flush_batch:
            batch_write_price(flush_batch)
            print_context(f"[{datetime.now().strftime('%H:%M:%S')}] 策略分析前强制入库 {len(flush_batch)}条最新tick")
    except Exception as e:
        print_context(f"⚠️策略分析前强制入库失败：{str(e)}")
    # =========================================================================

    # db_data返回的是中文键，同样执行追加英文别名
    db_data = get_db_data(ts_code=actual_code)
    if db_data is None:
        print_context(f"⚠️ [{actual_code}] tick样本不足5条，跳过本轮策略判断")
        return None  # 返回None给上层，上层判断if ctx is None就跳过条件计算，不抛异常
        # raise RuntimeError(f"获取数据库tick数据失败，actual_code={actual_code}，db_data为None（今日交易数据不足5条）")
    # db_data_with_eng = rename_dict_keys(db_data, trans_map)
    # market_ctx.update(db_data_with_eng)
    market_ctx.update(db_data)
    cur_time = datetime.now()
    market_ctx["小时"] = cur_time.hour
    # market_ctx["hour"] = cur_time.hour
    market_ctx["分钟"] = cur_time.minute
    # market_ctx["minute"] = cur_time.minute
    market_ctx["手数"] = shared_data.tscode_lots_dict.get(actual_code, 1)

    fut_info = get_future_info(symbol=str(actual_code), trade_price=db_data["最新价"])
    if shared_data.open_price is None or actual_code not in shared_data.open_price:
        open_info = get_open_price(actual_code)
    else:
        open_info = shared_data.open_price
    if fut_info is None:
        raise RuntimeError(f"获取合约 {actual_code} 的fut_info失败，返回None，无法继续交易")
    market_ctx.update(open_info[actual_code])
    market_ctx["交易状态"] = is_trade_status  # 加入函数对象以判断是否处于交易状态中
    market_ctx["冷却期"] = is_cooling  # 添加is_cooling判断是否在上次交易之后的冷却期
    market_ctx["交易费"] = fut_info["fee"]
    market_ctx["盈亏系数"] = fut_info["coefficient"]
    market_ctx["夜市"] = fut_info["night_trading"]
    # market_ctx["大盘走势"] = getattr(shared_data, "direction", "rise").lower()
    market_ctx["大盘走势"] = shared_data.get_direction().lower()
    market_ctx["K线时长"] = getattr(shared_data, "k_minutes", 1)
    market_ctx["获取价格频率"] = getattr(shared_data, "get_price_interval", 5)
    market_ctx["交易价"] = shared_data.trade_price
    eval_ctx = BASE_EVAL_TPL.copy()
    eval_ctx.update(market_ctx)
    shared_data.market_ctx_dict.update(eval_ctx)
    eval_ctx = rename_dict_keys(eval_ctx, trans_map)

    try:
        ctx_dump = pprint.pformat(eval_ctx, depth=3, width=140, compact=False)
        print_context(f"程序已获取 [{actual_code}] 期货品种的相关数据，等待条件匹配成立时下单！\n{ctx_dump}")
    except Exception as e:
        print_context(e)
    return eval_ctx


def check_rule(rule_info: dict, merged_cond: list, market_ctx: dict, rule_name: str):
    """
    校验单条策略，已经传入【公共条件+策略自身条件合并后的条件对象列表】
    merged_cond 元素格式: {"expr":"xxx","enable":bool,"desc":"xxx"}
    返回：(ok:bool, fail_items:list, condition_detail:list)
    """
    condition_detail = []
    # 修复：yaml顶层字段为 enable，不是 enabled
    if not rule_info.get("enable", False):
        condition_detail.append({"expr": "", "result": False, "reason": "策略enable关闭", "actual": {}, "desc": ""})
        print_context(f"--------策略[{rule_name}]条件明细--------")
        status = "✅满足" if condition_detail[0]["result"] else "❌不满足"
        print_context(f"{status} | expr:{condition_detail[0]['expr']} | desc:{condition_detail[0]['desc']} | reason:{condition_detail[0]['reason']} | actual:{condition_detail[0]['actual']}")
        return False, [{"expr": "", "reason": "策略enable关闭", "actual": {}}], condition_detail

    cond_list = merged_cond
    fail_items = []

    for cond_item in cond_list:
        # 取出条件对象字段，enable默认True，desc默认空字符串
        cond_enable = cond_item.get("enable", True)
        cond_expr = cond_item["expr"]
        cond_desc = cond_item.get("desc", "")

        # 当前条件被关闭，直接跳过，不计入失败
        if not cond_enable:
            condition_detail.append({
                "expr": cond_expr,
                "desc": cond_desc,
                "result": True,
                "reason": "条件enable关闭，跳过校验",
                "actual": {}
            })
            continue

        try:
            res = eval(cond_expr, market_ctx.copy())
            var_names = extract_expr_vars(cond_expr)
            actual_map = {}
            for vn in var_names:
                if vn in market_ctx:
                    actual_map[vn] = market_ctx[vn]
                else:
                    actual_map[vn] = "<missing>"
            if res:
                condition_detail.append({
                    "expr": cond_expr,
                    "desc": cond_desc,
                    "result": True,
                    "reason": "条件满足",
                    "actual": actual_map
                })
            else:
                condition_detail.append({
                    "expr": cond_expr,
                    "desc": cond_desc,
                    "result": False,
                    "reason": "条件返回False",
                    "actual": actual_map
                })
                fail_items.append({
                    "expr": cond_expr,
                    "desc": cond_desc,
                    "reason": "条件返回False",
                    "actual": actual_map
                })
        except NameError as e:
            condition_detail.append({
                "expr": cond_expr,
                "desc": cond_desc,
                "result": False,
                "reason": f"变量缺失:{str(e)}",
                "actual": {}
            })
            fail_items.append({
                "expr": cond_expr,
                "desc": cond_desc,
                "reason": f"变量缺失:{str(e)}",
                "actual": {}
            })
        except Exception as e:
            condition_detail.append({
                "expr": cond_expr,
                "desc": cond_desc,
                "result": False,
                "reason": f"执行异常:{str(e)}",
                "actual": {}
            })
            fail_items.append({
                "expr": cond_expr,
                "desc": cond_desc,
                "reason": f"执行异常:{str(e)}",
                "actual": {}
            })

    # 打印该策略每一个条件明细（会同时打印公共条件的校验结果）
    print_context(f"--------策略[{rule_name}]条件明细-------- >>> [{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}]")
    for item in condition_detail:
        status = "✅满足" if item["result"] else "❌不满足"
        print_context(f"{status} | expr:{item['expr']} | desc:{item['desc']} | reason:{item['reason']} | actual:{item['actual']}")
    try:
        _pp = f"{shared_data.pre_profit:.2f}" if shared_data.pre_profit is not None else "None"
        _pl = f"{shared_data.pre_loss:.2f}" if shared_data.pre_loss is not None else "None"
    except Exception:
        _pp, _pl = str(shared_data.pre_profit), str(shared_data.pre_loss)
    print_context(f"\n固定止盈值：{_pp} 固定止损值： {_pl} - 请与公共模块变量和下单参数表单校对！\n")
    ok = len(fail_items) == 0
    return ok, fail_items, condition_detail


def scan_all_rules(pool: dict, market_ctx: dict):
    detail_map = {}
    hit_list = []
    default_priority = 0
    # 取出公共条件，不存在返回空列表，元素是条件对象dict
    common_conditions = pool.get("common_conditions", [])
    print_context("=====公共条件校验=====")
    for cc in common_conditions:
        ce = cc.get("enable", True)
        if not ce:
            continue
        try:
            res = eval(cc["expr"], market_ctx.copy())
            print_context(f"公共条件 expr={cc['expr']} → 结果={res}")
        except Exception as e:
            print_context(f"公共条件 expr={cc['expr']} → 异常:{e}")

    for rule_name, rule_data in pool.items():
        # 跳过公共条件key，不要当做策略解析
        if rule_name in ["common_conditions", "temp_params"]:
            continue
        try:
            # 合并条件：公共条件放前面优先执行，全部都是条件对象字典列表
            raw_cond = rule_data.get("conditions", [])
            merged_cond = [*common_conditions, *raw_cond]
            ok, fails, condition_detail = check_rule(rule_data, merged_cond, market_ctx, rule_name)
        except Exception as e:
            sound_warning()
            print_context(f"严重警告：{'-' * 30}策略[{rule_name}]条件明细{'-' * 30}")
            print_context(f"❌策略整体异常：{str(e)}")
            detail_map[rule_name] = (False, [{"expr": "", "reason": f"策略整体异常:{str(e)}", "actual": {}}], [])
            print("\n")
            continue
        # detail_map存储三元组 (ok, fails, condition_detail)
        detail_map[rule_name] = (ok, fails, condition_detail)
        if ok:
            prio = rule_data.get("priority", default_priority)
            hit_list.append((prio, rule_name))
    hit_list.sort(key=lambda x: -x[0])
    hit_rule_names = [name for (p, name) in hit_list]
    return hit_rule_names, detail_map


def get_highest_priority_rule(hit_list):
    if not hit_list:
        return None
    return hit_list[0]


def eval_price_expression(expr, market_ctx: dict):
    if expr is None:
        return None
    if isinstance(expr, (int, float)):
        return expr
    try:
        val = eval(expr, market_ctx)
        return val
    except Exception as e:
        print(f"【表达式计算失败】expr={expr}, err={e}")
        return None


def calc_trade_pnl(trade_dir: str, cur_price: float, loss_price: float, profit_price: float, coefficient: float,
                   lot_size: int, total_fee: float):
    """计算止损、止盈对应的实际盈亏（已扣除双向手续费，纳入手数lot_size）
    total_fee：【1手双向手续费】，函数内部自动 × lot_size
    """
    pnl_loss = 0.0
    pnl_profit = 0.0
    total_fee_all = total_fee * lot_size
    if trade_dir == "rise":
        if loss_price == 0:
            pnl_loss = 0
        else:
            pnl_loss = (loss_price - cur_price) * coefficient * lot_size - total_fee_all
        if profit_price == 0:
            pnl_profit = 0
        else:
            pnl_profit = (profit_price - cur_price) * coefficient * lot_size - total_fee_all
    elif trade_dir == "fall":
        if loss_price == 0:
            pnl_loss = 0
        else:
            pnl_loss = (cur_price - loss_price) * coefficient * lot_size - total_fee_all
        if profit_price == 0:
            pnl_profit = 0
        else:
            pnl_profit = (cur_price - profit_price) * coefficient * lot_size - total_fee_all
    print_context(f"\n[预算]>>> 多空 {trade_dir} 手数：{lot_size} 手续费：{total_fee_all}\n"
                  f"亏损：{pnl_loss} 盈利：{pnl_profit}\n")
    return {
        "pnl_loss": round(pnl_loss, 2),
        "pnl_profit": round(pnl_profit, 2)
    }


def select_best_trade_rule(ts_code: str, ctx=None):
    """
    返回 (result_dict, detail_map)
    result_dict: {ts_code: {rule_id, priority, trade_params...}}，无命中返回 {}
    """
    if is_cooling() or not is_trade_period() or is_trade_status():
        _r = []
        if not is_trade_period():
            _r.append(f"非交易时段 - {datetime.datetime.now().strftime('%H:%M:%S')}")
        if is_cooling():
            try:
                with shared_data.variables_rlock:
                    _vt = shared_data.valid_time
                _r.append(f"冷却期至{_vt.strftime('%H:%M:%S')}")
            except Exception:
                _r.append("冷却期")
        if is_trade_status():
            _r.append(f"当前有持仓[{shared_data.ts_code}]")
        print_context(f"⏸策略分析暂停 >>> {' | '.join(_r)}")
        shared_data.trade_menu_dict = {}
        return {}, {}
    if ctx is None:
        ctx = get_market_ctx(ts_code)

    # =====按当前品种定位策略池（品种独立yaml，不存在则回退全局）=====
    cfg_path = get_effective_cfg_path(ts_code)
    current_pool = config_pool.get(cfg_path)
    if current_pool is None:
        print_context(f"⚠️ {ts_code} 对应策略文件 {os.path.basename(cfg_path)} 未加载，跳过本轮策略扫描")
        return {}, {}

    hit_rules, detail_map = scan_all_rules(current_pool, ctx)

    # ==========新增打印逻辑开始==========
    hit_count = len(hit_rules)
    print_context(f"[{ts_code}] 正在从条件池进行策略评估，评估结果 >>> 命中策略数：{hit_count}")
    for hit_rule_id in hit_rules:
        r_data = current_pool.get(hit_rule_id, {})
        prio = r_data.get("priority", 0)
        print_context(f"  命中策略 -> rule_id:{hit_rule_id}, priority:{prio}")
    # ==========新增打印逻辑结束==========

    best_rule_name = get_highest_priority_rule(hit_rules)

    if best_rule_name is None:
        print_context(f"[{ts_code}] 无最高优先级策略被选中")
        return {}, detail_map

    rule_data = current_pool[best_rule_name]

    trade_params_raw = rule_data.get("trade_params", {})
    priority = rule_data.get("priority", 0)

    # 打印最终选中策略
    print_context(f"[{ts_code}] ✅已选最优策略:{best_rule_name}, priority:{priority}")

    out = {
        "rule_id": best_rule_name,
        "priority": priority,
    }
    for k, v in trade_params_raw.items():
        if k in _NO_EVAL:
            out[k] = v
        else:
            out[k] = eval_price_expression(v, ctx)
        # =====================【核心新增代码：组装并写入shared_data.trade_menu_dict】=====================
    trade_menu = {"ts_code": ts_code, "产品代码": ts_code, "rule_id": best_rule_name,
                  "trade_direction": out.get("trade_direction"), "trade_time": datetime.now()}
    # 将解析完成后的trade_params全部灌入
    trade_menu.update(out)
    # 提取止盈价止损价，方便外部直接读取
    trade_menu["profit_price"] = out.get("profit_price")
    trade_menu["loss_price"] = out.get("loss_price")
    shared_data.trade_menu_dict = trade_menu
    # shared_data.trade_menu_dict.update(trade_menu)
    print_context(f"✅[{datetime.now().strftime('%H:%M:%S')}]-命中策略,合约交易参数信息设置>>>\n{shared_data.trade_menu_dict}")
    # ==============================================================================================

    return {ts_code: out}, detail_map


def order(ts_code=None):
    # print_context(f"当前进程工作目录 os.getcwd() = {os.getcwd()}")
    # print_context(f"cfg_pool完整路径预期 = {CFG_POOL_PATH}")
    global stop_flag
    try:
        print_context("【ORDER】进入order函数")
        ts_code = ts_code if ts_code is not None else shared_data.ts_code
        no_print = 0
        UI_CLICK_DELAY = 0.3

        while not stop_flag:
            # ===================== 每轮按当前品种定位策略文件，并检测变更热重载 =====================
            current_cfg_path = get_effective_cfg_path(ts_code)
            try:
                if os.path.exists(current_cfg_path):
                    mtime = os.stat(current_cfg_path).st_mtime
                    old_mtime = _last_cfg_mtime.get(current_cfg_path, 0.0)
                    if current_cfg_path not in config_pool:
                        print_context(f"【ORDER】首次初始化加载策略文件：{os.path.basename(current_cfg_path)}")
                        reload_config_pool(current_cfg_path)
                    elif mtime > old_mtime:
                        print_context(f"\n[{datetime.now().strftime('%H:%M:%S')}] 🔍检测到【{os.path.basename(current_cfg_path)}】已修改，执行热重载...")
                        reload_config_pool(current_cfg_path)
            except Exception as e:
                print_context(f"\n检测配置文件 {current_cfg_path} 变更异常：{e}")

            current_pool = config_pool.get(current_cfg_path)
            if current_pool is None:
                print_context(f"⚠️ {ts_code} 策略文件 {os.path.basename(current_cfg_path)} 未加载成功，本轮跳过")
                sleep(5)
                continue
            # =====================================================================================

            # ===================== 【新增】按当前user_type校验今日平仓上限 =====================
            current_user_type = getattr(shared_data, "user_type", 0)
            reach_max, curr_cnt, max_cnt = is_user_reach_max_limit(current_user_type)
            if reach_max:
                print_context(f"🚫user_type={current_user_type}，今日平仓 {curr_cnt}/{max_cnt}，到达上限，禁止新开仓，持仓仍可执行自动平仓。")
                sleep(5)
                continue
            # =================================================================================

            cond_time = is_trade_period()
            cond_hold = is_trade_status()
            cooling = is_cooling()
            reasons = []
            if not cond_time:
                reasons.append(f"期货休市中‑[{datetime.now().strftime('%A')}]")
            if cond_hold:
                reasons.append(f"| 当前有持仓 - [{shared_data.ts_code}] |")
            if cooling:
                reasons.append(f"| 交易冷却期 |")
            try:
                if reasons:
                    if no_print > 10:
                        with shared_data.variables_rlock:
                            v_time = shared_data.valid_time
                        print(f"\r[{datetime.now().strftime('%H:%M:%S')}]-当前不满足交易条件 - {' '.join(reasons)}", flush=True, end="")
                        no_print = 0
                    sleep(1)
                    continue
                no_print += 1

                signal_res, detail_map = select_best_trade_rule(ts_code)
                if signal_res:
                    params = signal_res[ts_code]
                    shared_data.strategy_id = params["rule_id"]
                    rule_cfg = current_pool.get(params["rule_id"], {})
                    shared_data.trade_period = rule_cfg.get("trade_period", "")
                    trade_dir = params.get("trade_direction")
                    loss_price = params.get("loss_price")  # 止损价
                    profit_price = params.get("profit_price")  # 止盈价
                    rule_id = params["rule_id"]

                    ok_flag, fail_list, _ = detail_map[rule_id]
                    rule_data = current_pool[rule_id]
                    rule_comment = rule_data.get("comment", "无策略描述")
                    if ok_flag:
                        print_context(f"[{datetime.now().strftime('%H:%M:%S')}]✅命中策略:{rule_id}｜策略说明：{rule_comment}，全部条件校验通过")
                    else:
                        print_context(f"❌策略:{rule_id},存在不满足条件:{fail_list}")

                    if trade_dir and loss_price is not None and profit_price is not None:
                        # ----------------核心修改：优先应用trade_params的pre_profit/pre_loss----------------
                        strat_pre_profit = params.get("pre_profit")
                        strat_pre_loss = params.get("pre_loss")

                        # 标记：策略是否存在自定义预设置，存在则禁止后续calc逻辑覆盖
                        lots = shared_data.tscode_lots_dict.get(ts_code, 1)  # 手动设置止损止盈时是按每1手设定
                        use_strat_pre_setting = False
                        final_cloud_profit = 0
                        final_cloud_loss = 0
                        final_cloud_break = 0

                        if strat_pre_profit is not None:
                            shared_data.pre_profit = float(strat_pre_profit) * lots
                            print_context(f"📌策略[{rule_id}]已设置固定止盈值： pre_profit={shared_data.pre_profit:.2f} - [{datetime.now().strftime('%H:%M:%S')}]")
                            use_strat_pre_setting = True
                        if strat_pre_loss is not None:
                            shared_data.pre_loss = float(strat_pre_loss) * lots
                            print_context(f"📌策略[{rule_id}]已设置固定止损值： pre_loss={shared_data.pre_loss:.2f} - [{datetime.now().strftime('%H:%M:%S')}]")
                            use_strat_pre_setting = True

                        # --------------进入下单分支立刻上锁，防止本轮循环两次触发下单操作-------------------------------------------------------------------
                        with shared_data.variables_rlock:
                            if shared_data.ui_busy:
                                print_context("⚠️ui正在处理委托，跳过本次开仓，防止重复下单")
                                continue
                            shared_data.ui_busy = True
                            shared_data.valid_time = datetime.now() + timedelta(
                                minutes=shared_data.valid_trade_interval)
                        try:
                            # ===================== 下单前：强制校验并设置期货代码控件 =====================
                            with shared_data.ctrl_rlock:
                                code_ctrl = shared_data.ths_common_control['期货代码']
                                lock_ctrl = shared_data.ths_common_control["商品锁"]
                            window = shared_data.trade_window
                            current_code = code_ctrl.window_text().strip()

                            if current_code != ts_code:
                                # 代码不一致，需要修改
                                if not code_ctrl.is_enabled():
                                    lock_ctrl.click_input()
                                    sleep(UI_CLICK_DELAY)
                                    print_context(f"【品种预校验】代码框锁定，先解锁，准备写入 {ts_code}")

                                write_ok = False
                                try:
                                    code_ctrl.set_text(ts_code)
                                    sleep(UI_CLICK_DELAY)
                                    if code_ctrl.window_text().strip() == ts_code:
                                        write_ok = True
                                        print_context(f"【品种预校验】set_text成功写入品种：{ts_code}")
                                    else:
                                        print_context(f"【品种预校验】set_text写入后校验不匹配，降级simulate_input")
                                except Exception as e:
                                    print_context(f"【品种预校验】set_text异常 {repr(e)}，降级simulate_input")

                                if not write_ok:
                                    simulate_input(ctrl=code_ctrl, window=window, value=ts_code)
                                    sleep(UI_CLICK_DELAY)
                                    print_context(f"【品种预校验】simulate_input执行输入：{ts_code}")

                                # 输入完成锁定
                                lock_ctrl.click_input()
                                sleep(UI_CLICK_DELAY)
                            else:
                                # 代码已经一致，保证锁定
                                if code_ctrl.is_enabled():
                                    lock_ctrl.click_input()
                                    sleep(UI_CLICK_DELAY)
                                    print_context(f"【品种预校验】品种已是{ts_code}，未锁定，已锁定")
                                else:
                                    print_context(f"【品种预校验】品种已是{ts_code}，已锁定，无需操作")

                            # 最终强校验，代码不对直接阻断下单
                            final_code = code_ctrl.window_text().strip()
                            if final_code != ts_code:
                                raise RuntimeError(f"【下单阻断】期货代码控件校验失败！控件:{final_code} 目标:{ts_code}")
                            # ===========================================================================

                            # 根据trade_dir点击多空控件同时返回即时交易价
                            cur_price = auto_trade(trade_dir)

                            lot_size = shared_data.tscode_lots_dict.get(ts_code, 1)
                            fut_info = get_future_info(ts_code, cur_price)
                            total_fee = fut_info.get('fee', 0) * 2 * lot_size
                            coefficient = fut_info.get('coefficient', 10)

                            # 方向合法性校验标记
                            price_valid = True
                            if trade_dir == "rise":
                                # 多单：止损 < 开仓，止盈 > 开仓；0代表不挂该单
                                if loss_price != 0 and loss_price >= cur_price:
                                    print_context(
                                        f"❌【多单云设置价格非法】手数：{lot_size} 交易价：{cur_price} 止损价：{loss_price} 止盈价：{profit_price} | 要求：止损 < 开仓价"
                                    )
                                    price_valid = False
                                if profit_price != 0 and profit_price <= cur_price:
                                    print_context(
                                        f"❌【多单云设置价格非法】手数：{lot_size} 交易价：{cur_price} 止损价：{loss_price} 止盈价：{profit_price} | 要求：止盈 > 开仓价"
                                    )
                                    price_valid = False

                            elif trade_dir == "fall":
                                # 空单：止损 > 开仓，止盈 < 开仓；0代表不挂该单
                                if loss_price != 0 and loss_price <= cur_price:
                                    print_context(
                                        f"❌【空单云设置价格非法】手数：{lot_size} 交易价：{cur_price} 止损价：{loss_price} 止盈价：{profit_price} | 要求：止损 > 开仓价"
                                    )
                                    price_valid = False
                                if profit_price != 0 and profit_price >= cur_price:
                                    print_context(
                                        f"❌【空单云设置价格非法】手数：{lot_size} 交易价：{cur_price} 止损价：{loss_price} 止盈价：{profit_price} | 要求：止盈 < 开仓价"
                                    )
                                    price_valid = False

                            if not price_valid:
                                print_context(f"⚠️价格校验不通过，跳过设置云条件单，本轮下单仅成交，不挂云止损止盈保本单")
                                continue

                            # ========= 纳入lot_size手数，计算止盈盈亏值 =========
                            pnl_result = calc_trade_pnl(
                                trade_dir=trade_dir,
                                cur_price=cur_price,
                                loss_price=loss_price,
                                profit_price=profit_price,
                                coefficient=coefficient,
                                lot_size=lot_size,
                                total_fee=total_fee
                            )
                            calc_profit_val = pnl_result["pnl_profit"]  # 计算出的止盈盈亏(元)

                            # ========== 云单三要素：止盈价 / 止损价 / 保本价差 ==========
                            if not use_strat_pre_setting:
                                if calc_profit_val < 50:  # 当策略计算出的盈利值小于50时
                                    shared_data.pre_profit = 50
                                    shared_data.pre_loss = 0.0
                                    final_cloud_profit = 0
                                    final_cloud_loss = 0
                                elif calc_profit_val > 200:
                                    shared_data.pre_profit = 200
                                    shared_data.pre_loss = 0.0
                                    final_cloud_profit = profit_price
                                    final_cloud_loss = 0
                                else:
                                    shared_data.pre_profit = calc_profit_val
                                    shared_data.pre_loss = 0.0
                                    final_cloud_profit = profit_price
                                    final_cloud_loss = 0
                            else:
                                final_cloud_profit = profit_price
                                final_cloud_loss = loss_price

                            # ===== 【修正版】云保本差值 hold_value 计算 =====
                            final_cloud_break = 0
                            candidate_A = 0.0
                            # 候选A：有合法云止盈价时，按开仓价与云止盈价的价差*0.9
                            if final_cloud_profit and final_cloud_profit > 0:
                                candidate_A = abs(cur_price - final_cloud_profit) * 0.9

                            candidate_B = 0.0
                            # 候选B：只要单手pre_profit>0，就按公式：pre_profit * 0.9 / coefficient
                            # 重点：这里的 pre_profit 必须是【单手金额】，不是总金额！
                            if shared_data.pre_profit > 0 and coefficient > 0:
                                candidate_B = shared_data.pre_profit * 0.9 / coefficient

                            # ---------------- temp_hold_value 优先逻辑【新增】----------------
                            temp_params = current_pool.get("temp_params", {})
                            temp_hold_val = temp_params.get("temp_hold_value", 0)
                            if (temp_hold_val or 0) > 0:
                                pick_spread = temp_hold_val
                                print_context(f"📌临时参数生效：temp_hold_value={temp_hold_val}，跳过自动保本测算")
                            else:
                                pick_spread = max(candidate_A, candidate_B)
                            # ----------------------------------------------------------------

                            final_cloud_break = int(pick_spread) if pick_spread > 0 else 0

                            print_context(
                                f"📐保本差值测算: candidate_A(云价价差)={candidate_A:.2f}, "
                                f"candidate_B(pre_profit折算)={candidate_B:.2f}, "
                                f"pre_profit(单手)={shared_data.pre_profit:.2f}, coefficient={coefficient} → 最终hold_value={final_cloud_break}"
                            )

                            # =====新规则保本差值计算方法=====
                            temp_params = current_pool.get("temp_params", {})
                            temp_hold_val = temp_params.get("temp_hold_value", 0)
                            if temp_hold_val is None:
                                temp_hold_val = 0

                            # 规则分支：优先判断是否存在有效固定止盈pre_profit
                            if shared_data.pre_profit > 0:
                                # 有固定止盈：保本差值 = (pre_profit / coefficient)
                                if coefficient > 0:
                                    pick_spread = (shared_data.pre_profit / coefficient)
                                else:
                                    pick_spread = 0
                                print_context(
                                    f"📐保本差值【固定止盈分支】：pre_profit={shared_data.pre_profit:.2f}, coefficient={coefficient}, lot_size={lot_size} → pick_spread={pick_spread:.2f}"
                                )
                            else:
                                # 无有效固定止盈：使用temp_hold_value，0/空则不启用保本
                                pick_spread = temp_hold_val
                                print_context(
                                    f"📐保本差值【临时参数分支】：pre_profit无有效值，使用temp_hold_value={temp_hold_val}"
                                )

                            print_context(f"📌策略已配置pre_profit/pre_loss，使用策略原始云参数，保本值由盈亏计算")
                            shared_data.hold_value = final_cloud_break
                            shared_data.loss_profit_param["云止损单"] = final_cloud_loss
                            shared_data.loss_profit_param["云止盈单"] = final_cloud_profit
                            shared_data.loss_profit_param["云保本单"] = final_cloud_break

                            # 下单时务必打印完整设置信息
                            set_msg = (
                                f"【下单设置详情 - {'模拟用户' if shared_data.user_type == 0 else '君安用户'}】 | "
                                f"交易下单时间： {datetime.now().strftime('%H:%M:%S')}\n品种:{ts_code},"
                                f"方向:{trade_dir},手数lot_size={lot_size}\n"
                                f"成交参考价cur_price={cur_price:.2f} 固定止盈(期值)：{shared_data.pre_profit:.2f} "
                                f"固定止损(期值)：{shared_data.pre_loss:.2f}\n"
                                f"止盈盈亏(差价)={calc_profit_val:.2f}元\n"
                                f"市场撮合时间：{shared_data.trade_menu_dict.get('trade_time', '----')}\n"
                                f"云止盈价={final_cloud_profit},云止损价={final_cloud_loss},云保本差价={final_cloud_break}"
                            )
                            print_context(f"{set_msg}")

                            # 持仓行查找、右键云单全部交给 connect_ths.set_loss_profit 内部实现
                            try:
                                set_loss_profit()
                            except Exception as e:
                                print_context(f"⚠️调用set_loss_profit设置云条件单异常：{str(e)}")

                        except Exception as e:
                            # 捕获auto_trade及后续下单业务异常
                            err_txt = f"order内下单业务异常：{str(e)}\n{traceback.format_exc()}"
                            print(err_txt, flush=True)
                            sleep(1)
                        finally:
                            # 无论下单成功/失败，释放ui_busy
                            with shared_data.variables_rlock:
                                shared_data.ui_busy = False
                    else:
                        print_context("参数不全，跳过本次下单")
                sleep(5)
            except Exception as e:
                err_txt = f"order线程内层循环异常：{str(e)}\n{traceback.format_exc()}"
                print(err_txt, flush=True)
                sleep(1)
        # end while
    except Exception as e:
        err_txt = f"order线程顶层异常：{str(e)}\n{traceback.format_exc()}"
        print(err_txt, flush=True)
        sleep(1)

if __name__ == "__main__":
    reset_temp_params_in_yaml(ts_code="m2701")
    # exit()
    # from core.connect_ths import local_control

    # shared_data.ts_code = "m2701"
    # res = get_market_ctx(ts_code=shared_data.ts_code)
    # print(res)
    # local_control()
    # select_best_trade_rule(ts_code='m2701')
    # order()
    exit()

    # reset_temp_params_in_yaml("c2701")
    try:
        res = get_market_ctx()
        print("get_market_ctx 返回：", res)
    except Exception as e:
        print("get_market_ctx 异常：", e)
        import traceback

        traceback.print_exc()
