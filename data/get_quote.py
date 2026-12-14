# -*- coding: utf-8 -*-
"""
开盘价获取模块（get_quote.py 改版 GUI 弹窗录入版）
变更：
1. 独立 tkinter 窗口对话框，三个输入框：开盘价、昨结算价、昨收盘价
2. 新增函数：保存成功后删除该品种全部其他旧 openprice json，只保留当前新文件
3. 弹窗期间标记 shared_data.is_manual_inputing，供 main.py 屏蔽日志刷屏
4. 移除控制台 input、控制台 5 分钟超时；保留最多重试 3 次录入机会
5. 网络三次失败不再历史缓存兜底，只走 GUI 人工录入
6. 20:59 之后缓存文件名日期 +1 天规则不变
"""
import os
import re
import json
import random
import tkinter as tk
from tkinter import ttk, messagebox
from datetime import datetime, timedelta
from time import sleep

import requests
from http.client import RemoteDisconnected

from public.jiaoyisuo import futures_info, get_future_info
from public.agent import get_headers
from public import shared_data
from public.print_context import print_context
from public.shared_data import get_data_cache_dir


EXCHANGE_CODE = {
    "上期所": 113,
    "大商所": 114,
    "郑商所": 115,
    "能源中心": 142,
    "中金所": 220,
}

QUOTE_URL = "https://push2.eastmoney.com/api/qt/ulist.np/get"

DAY_POLL_START = (8, 59, 0)
DAY_POLL_END = (8, 59, 59)
NIGHT_POLL_START = (20, 59, 0)
NIGHT_POLL_END = (20, 59, 59)

CACHE_FILE_RE = re.compile(r"^([a-z]+\d{3,4})_(\d{8})_openprice\.json$")

_BOOTSTRAP_DONE = set()
_MAX_INPUT_RETRY = 3


def _cache_folder() -> str:
    folder = os.path.join(get_data_cache_dir(), "open_price")
    os.makedirs(folder, exist_ok=True)
    return folder


def _cache_path(target_code: str, date_str: str) -> str:
    return os.path.join(_cache_folder(), f"{target_code}_{date_str}_openprice.json")


def _target_cache_date_str(now: datetime) -> str:
    if now.hour >= 20 and now.minute >= 59:
        target_day = now + timedelta(days=1)
    else:
        target_day = now
    return target_day.strftime("%Y%m%d")


def _is_in_poll_window(now: datetime) -> bool:
    h, m, s = now.hour, now.minute, now.second
    if (h == DAY_POLL_START[0] and m == DAY_POLL_START[1]
            and DAY_POLL_START[2] <= s <= DAY_POLL_END[2]):
        return True
    if (h == NIGHT_POLL_START[0] and m == NIGHT_POLL_START[1]
            and NIGHT_POLL_START[2] <= s <= NIGHT_POLL_END[2]):
        return True
    return False


def _delete_all_other_cache_for_code(target_code: str, keep_file: str):
    """
    删除同一个合约所有旧缓存文件，只保留 keep_file
    """
    folder = _cache_folder()
    try:
        names = os.listdir(folder)
    except Exception as e:
        print_context(f"[WARN] 扫描缓存目录失败，无法清理旧文件: {e}")
        return

    for name in names:
        m = CACHE_FILE_RE.match(name)
        if not m:
            continue
        code = m.group(1)
        if code != target_code:
            continue
        full_path = os.path.join(folder, name)
        if full_path == keep_file:
            continue
        try:
            os.remove(full_path)
            print_context(f"[INFO] 删除旧缓存：{name}")
        except Exception as e:
            print_context(f"[WARN] 删除旧缓存失败 {name}: {e}")


def _get_variables_lock():
    return getattr(shared_data, "variables_rlock", None)


def _update_shared_open_price(target_code: str, data_item: dict) -> None:
    lock = _get_variables_lock()
    if lock is not None:
        with lock:
            if not isinstance(getattr(shared_data, "open_price", None), dict):
                shared_data.open_price = {}
            shared_data.open_price[target_code] = data_item
    else:
        if not isinstance(getattr(shared_data, "open_price", None), dict):
            shared_data.open_price = {}
        shared_data.open_price[target_code] = data_item


def _resolve_current_ts(ts_code=None) -> str:
    if ts_code:
        current_ts = ts_code
    else:
        current_ts = (shared_data.ts_code or "").strip() or getattr(
            shared_data, "default_tscode", ""
        )
    return current_ts.strip().lower()


def _get_trigger_map() -> dict:
    if not hasattr(shared_data, "open_price_trigger_done") or shared_data.open_price_trigger_done is None:
        shared_data.open_price_trigger_done = {}
    return shared_data.open_price_trigger_done


def _has_night_session(target_code: str) -> bool:
    try:
        info = get_future_info(symbol=target_code) or {}
        return bool(info.get("night_trading", False))
    except Exception as e:
        print_context(f"[{target_code}] 获取夜盘信息失败，判定为无夜盘, err:{str(e)}")
        return False


def _fetch_remote_open_price(target_code: str) -> dict:
    prefix = target_code[:-4]
    try:
        exchange = futures_info[prefix]["exchange"]
    except Exception as e:
        raise Exception(f"品种 {target_code} 未配置交易所信息: {e}")

    if exchange == "郑商所":
        req_code = target_code[:-4].upper() + target_code[-3:]
    else:
        req_code = target_code

    resp = None
    last_err = None
    for r in range(3):
        try:
            sleep(random.uniform(0.5, 1.5))
            sess = requests.Session()
            resp = sess.get(
                url=QUOTE_URL,
                params={
                    "fltt": 2,
                    "invt": 2,
                    "secids": f"{EXCHANGE_CODE[exchange]}.{req_code}",
                    "fields": "f12,f28,f17,f18,f3,f4",
                },
                headers=get_headers() | {"Accept": "*/*", "Connection": "close"},
                timeout=12,
            )
            sess.close()
            break
        except (
            RemoteDisconnected,
            requests.exceptions.ConnectionError,
            requests.exceptions.Timeout,
        ) as e:
            last_err = e
            print(f"\r[WARN] 获取开盘价错误[{r + 1}/3]:{str(e)}", flush=True, end="")
            sleep(random.uniform(1.5, 3.0))

    if resp is None:
        raise Exception(f"三次网络请求全部失败: {last_err}")

    ret_json = resp.json()
    diff_list = (ret_json.get("data") or {}).get("diff") or []
    if not diff_list:
        raise Exception("行情接口返回 diff 为空，无合约数据")
    item = diff_list[0]

    data_item = {
        "ts_code": target_code,
        "交易所": exchange,
        "今日开盘价": item.get("f17", 0.0),
        "昨日结算价": item.get("f28", 0.0),
        "昨日收盘价": item.get("f18", 0.0),
    }

    if float(data_item["今日开盘价"]) <= 0:
        raise Exception("返回开盘价为 0，数据无效")
    return data_item


def _load_cache_to_shared(cache_file: str, target_code: str, tag: str) -> bool:
    try:
        with open(cache_file, "r", encoding="utf-8") as fp:
            data = json.load(fp)
        _update_shared_open_price(target_code, data)
        _BOOTSTRAP_DONE.add(target_code)
        print_context(
            f"[{datetime.now().strftime('%H:%M:%S')}] ✅ {tag} >>> "
            f"{os.path.basename(cache_file)}"
        )
        return True
    except Exception as e:
        print_context(f"[WARN] 缓存读取损坏 {cache_file}, err:{str(e)}")
        return False


def show_price_input_dialog(target_code: str):
    """
    独立弹窗函数：三个输入框，开盘价 / 昨结算价 / 昨收盘价
    返回字典 {open, settle, close} 或 None（取消/关闭/超时）
    """
    result = None
    timeout_task_id = None

    def on_ok():
        nonlocal result
        if timeout_task_id is not None:
            root.after_cancel(timeout_task_id)
        try:
            open_val = float(entry_open.get().strip())
            settle_val = float(entry_settle.get().strip() or "0")
            close_val = float(entry_close.get().strip() or "0")
            if open_val <= 0:
                messagebox.showerror("校验失败", "开盘价必须大于 0")
                return
            result = {
                "open": open_val,
                "settle": settle_val,
                "close": close_val
            }
            root.destroy()
        except ValueError:
            messagebox.showerror("格式错误", "请输入合法数字")

    def on_cancel():
        nonlocal result
        if timeout_task_id is not None:
            root.after_cancel(timeout_task_id)
        result = None
        root.destroy()

    def on_timeout():
        nonlocal result
        print_context(f"[手动录入] {target_code} 弹窗 1 分钟超时，自动取消")
        result = None
        root.destroy()

    root = tk.Tk()
    root.title(f"手动录入开盘信息 - {target_code}")
    root.protocol("WM_DELETE_WINDOW", on_cancel)

    base_w = 320
    base_h = 180
    root.geometry(f"{base_w}x{base_h}")

    # 窗口在屏幕居中
    root.update_idletasks()
    sw = root.winfo_screenwidth()
    sh = root.winfo_screenheight()
    x = (sw - base_w) // 2
    y = (sh - base_h) // 2
    root.geometry(f"{base_w}x{base_h}+{x}+{y}")

    # 让 frame 本身在 root 里水平居中
    frame = ttk.Frame(root, padding=12)
    frame.place(relx=0.5, rely=0.5, anchor="center")

    frame.grid_columnconfigure(0, weight=0)
    frame.grid_columnconfigure(1, weight=0)

    ttk.Label(frame, text="今日开盘价：").grid(row=0, column=0, sticky="w", pady=3)
    entry_open = ttk.Entry(frame, width=14)
    entry_open.grid(row=0, column=1, padx=8, pady=3)

    ttk.Label(frame, text="昨日结算价：").grid(row=1, column=0, sticky="w", pady=3)
    entry_settle = ttk.Entry(frame, width=14)
    entry_settle.grid(row=1, column=1, padx=8, pady=3)

    ttk.Label(frame, text="昨日收盘价：").grid(row=2, column=0, sticky="w", pady=3)
    entry_close = ttk.Entry(frame, width=14)
    entry_close.grid(row=2, column=1, padx=8, pady=3)

    root.bind("<Return>", lambda e: on_ok())

    btn_frame = ttk.Frame(frame)
    btn_frame.grid(row=3, column=0, columnspan=2, pady=10)
    ttk.Button(btn_frame, text="确定", command=on_ok).pack(side="left", padx=5)
    ttk.Button(btn_frame, text="取消", command=on_cancel).pack(side="left", padx=5)

    timeout_ms = 5 * 60 * 1000
    timeout_task_id = root.after(timeout_ms, on_timeout)

    root.grab_set()
    root.mainloop()
    return result


def manual_input_open_price(ts_code=None):
    """
    调用独立 GUI 弹窗录入，最多重试 _MAX_INPUT_RETRY 次
    """
    target_code = _resolve_current_ts(ts_code)
    if not target_code:
        print_context("[WARN] 手动录入：品种为空，无法录入")
        return None

    now = datetime.now()
    target_date_str = _target_cache_date_str(now)
    prefix = target_code[:-4]
    try:
        exchange = futures_info[prefix]["exchange"]
    except Exception:
        exchange = "未知"

    for attempt in range(1, _MAX_INPUT_RETRY + 1):
        print_context(f"[手动录入 {attempt}/{_MAX_INPUT_RETRY}] 网络拉取失败，弹出录入窗口")
        vals = show_price_input_dialog(target_code)
        if vals is None:
            print_context("[手动录入] 用户取消录入")
            return None

        data_item = {
            "ts_code": target_code,
            "交易所": exchange,
            "今日开盘价": vals["open"],
            "昨日结算价": vals["settle"],
            "昨日收盘价": vals["close"],
            "日期": now.strftime("%Y%m%d %H:%M:%S"),
            "来源": "手动录入",
        }
        cache_file = _cache_path(target_code, target_date_str)
        try:
            with open(cache_file, "w", encoding="utf-8") as fp:
                json.dump(data_item, fp, ensure_ascii=False, indent=4)
        except Exception as e:
            print_context(f"[ERROR] 手动录入缓存写入失败 {cache_file}: {e}")
            continue

        # 保存成功：删掉同合约其它旧文件，只保留这份
        _delete_all_other_cache_for_code(target_code, cache_file)

        _update_shared_open_price(target_code, data_item)
        _BOOTSTRAP_DONE.add(target_code)
        trigger_map = _get_trigger_map()
        mark_key = f"{target_code}_{target_date_str}"
        trigger_map[mark_key] = True
        print_context(f"✅ 手动录入完成，已保存：{os.path.basename(cache_file)}")
        return data_item

    print_context("[手动录入] 录入次数用尽，放弃")
    return None


def get_open_price(ts_code=None, force_refresh: bool = False):
    """
    核心函数，签名不变，内置轮询等待窗口
    """
    target_code = _resolve_current_ts(ts_code)
    if not target_code:
        print_context("[WARN] shared_data 品种为空，跳过本轮开盘价获取")
        return None

    while True:
        now = datetime.now()
        target_date_str = _target_cache_date_str(now)
        cache_file = _cache_path(target_code, target_date_str)
        trigger_map = _get_trigger_map()
        mark_key = f"{target_code}_{target_date_str}"

        if os.path.exists(cache_file) and not force_refresh:
            if _load_cache_to_shared(cache_file, target_code, "本地缓存文件加载开盘信息"):
                return shared_data.open_price

        in_poll_window = _is_in_poll_window(now)
        allow_network = force_refresh or in_poll_window or (target_code not in _BOOTSTRAP_DONE)

        if not allow_network:
            sleep(0.2)
            continue

        try:
            data_item = _fetch_remote_open_price(target_code)
        except Exception as err:
            print_context(f"[ERROR] 开盘价网络拉取失败: {err}，进入人工录入流程")
            manual_data = manual_input_open_price(ts_code=target_code)
            if manual_data:
                return shared_data.open_price
            return None

        data_item["日期"] = now.strftime("%Y%m%d %H:%M:%S")
        with open(cache_file, "w", encoding="utf-8") as fp:
            json.dump(data_item, fp, ensure_ascii=False, indent=4)

        # 网络拉取成功：删除同合约其它旧缓存，只保留新文件
        _delete_all_other_cache_for_code(target_code, cache_file)

        _update_shared_open_price(target_code, data_item)
        _BOOTSTRAP_DONE.add(target_code)
        trigger_map[mark_key] = True
        print_context(f"✅ 开盘价拉取成功，已保存：{os.path.basename(cache_file)}")
        return shared_data.open_price


def refresh_night_open_price(ts_code=None):
    if getattr(shared_data, "stop_flag", False):
        return False
    target_code = _resolve_current_ts(ts_code)
    if not target_code:
        return False
    now = datetime.now()
    if not _is_in_poll_window(now):
        return False
    if not _has_night_session(target_code):
        return False
    data = get_open_price(ts_code=target_code, force_refresh=True)
    return data is not None


if __name__ == "__main__":
    shared_data.open_price_trigger_done = {}
    shared_data.stop_flag = False
    shared_data.is_manual_input = False
    print(get_open_price(ts_code="jd2701"))
