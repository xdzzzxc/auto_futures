import os
from public import shared_data
import sqlite3
import pandas as pd
import time
from functools import wraps
from public import print_context
from public.jiaoyisuo import get_future_info
from datetime import datetime, timedelta
from public.shared_data import get_data_cache_dir
import threading

TABLE_MAX_ROWS = 20700
# 全局数据库锁
_db_lock = threading.RLock()

# 锁冲突重试装饰器
def _retry_on_lock(max_retries=5, delay=0.3):
    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            for i in range(max_retries):
                try:
                    return func(*args, **kwargs)
                except sqlite3.OperationalError as e:
                    if "database is locked" in str(e):
                        time.sleep(delay * (i + 1))
                        continue
                    raise
            print_context.print_context(f"重试{max_retries}次仍被锁定，放弃")
            return None
        return wrapper
    return decorator

# 目录初始化
BASE_DIR = get_data_cache_dir()
db_folder = os.path.join(BASE_DIR, "db")
os.makedirs(db_folder, exist_ok=True)
# 统一固定单库文件
FIXED_DB_PATH = os.path.join(db_folder, "price_db.db")

def get_short_code(full_ts_code: str) -> str:
    return full_ts_code[:-4]

# 联合主键表结构
def init_table(db_path: str):
    create_sql = """
    CREATE TABLE IF NOT EXISTS price_data (
        record_time TEXT NOT NULL,
        price REAL NOT NULL,
        ts_code TEXT NOT NULL,
        PRIMARY KEY(record_time, ts_code)
    )
    """
    with sqlite3.connect(db_path, timeout=10) as conn:
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA cache_size = -2000;")
        conn.execute(create_sql)

def trim_old_data(db_path: str):
    with _db_lock:
        with sqlite3.connect(db_path, timeout=10) as conn:
            cur = conn.cursor()
            cur.execute("SELECT COUNT(*) FROM price_data")
            total = cur.fetchone()[0]
            if total > TABLE_MAX_ROWS + 600:  # 缓冲10分钟进行验证删除20700以上的记录
                del_num = total - TABLE_MAX_ROWS
                del_sql = """
                DELETE FROM price_data
                WHERE record_time IN (
                    SELECT record_time FROM price_data ORDER BY record_time ASC LIMIT ?
                )
                """
                cur.execute(del_sql, (del_num,))
                conn.commit()

def batch_write_price(batch_list):
    # 先全局校验所有数据，过滤无效行
    valid_all = []
    for price_list in batch_list:
        if len(price_list) != 3:
            print_context.print_context("参数长度错误")
            continue

        record_time, price, ts_code = price_list
        record_time = str(record_time).strip()
        ts_code = str(ts_code).strip()

        if not record_time or not ts_code:
            print_context.print_context("时间/合约码为空，跳过入库")
            continue

        try:
            price_float = float(str(price).strip())
        except (ValueError, TypeError):
            print_context.print_context("价格格式错误，跳过入库")
            continue
        valid_all.append((record_time, price_float, ts_code))

    if not valid_all:
        return

    # 统一只写入固定单库 price_db.db
    db_path = FIXED_DB_PATH
    try:
        init_table(db_path)
        insert_sql = "INSERT OR IGNORE INTO price_data (record_time, price, ts_code) VALUES (?, ?, ?)"
        with _db_lock:
            with sqlite3.connect(db_path, timeout=10) as conn:
                conn.executemany(insert_sql, valid_all)
        trim_old_data(db_path)
        # print_context.print_context(f"\n✅ 批量写入完成：{db_path} 共{len(valid_all)}条")
    except Exception as e:
        print_context.print_context(f"批量入库异常 db:{db_path} err:{e}")

def flush_remain_buffer():
    """程序关闭/读库前刷新缓冲区"""
    with shared_data.buffer_lock:
        remain = shared_data.price_buffer.copy()
        shared_data.price_buffer.clear()
    if remain:
        batch_write_price(remain)

@_retry_on_lock()
def read_db(full_ts_code, all_data: bool = False):
    """
    :param full_ts_code: 合约代码
    :param all_data: False=自动时段过滤；True=读取该合约全部记录（调试/锚点查询）
    """
    flush_remain_buffer()
    db_path = FIXED_DB_PATH

    if not os.path.exists(db_path):
        print_context.print_context(f"{db_path} - (价格数据库文件不存在！)")
        return None

    info = get_future_info(full_ts_code)
    has_night_session = info.get("night_trading", False)

    conds = []
    params = []
    # 固定筛选品种
    conds.append("ts_code = ?")
    params.append(full_ts_code)

    if not all_data:
        # 自动时段过滤
        now = datetime.now()
        if has_night_session:
            start_dt = (now - timedelta(days=1)).replace(hour=21, minute=0, second=0, microsecond=0)
        else:
            start_dt = now.replace(hour=9, minute=0, second=0, microsecond=0)
        start_time = start_dt.strftime("%Y%m%d%H%M%S")
        conds.append("record_time >= ?")
        params.append(start_time)

    base_sql = "SELECT * FROM price_data"
    if conds:
        base_sql += " WHERE " + " AND ".join(conds)

    sql = f"{base_sql} ORDER BY record_time DESC"

    try:
        with sqlite3.connect(db_path, timeout=10) as conn:
            df = pd.read_sql(sql, conn, params=params)
        df["dt"] = pd.to_datetime(df["record_time"], format="%Y%m%d%H%M%S")
        return df
    except Exception as e:
        print_context.print_context(f"读取数据库异常: {str(e)}")
        return None

def _pick_anchor_by_window(df: pd.DataFrame, window_start: str, window_end: str):
    """
    只根据时分筛选窗口，窗口内按dt降序，取最新一条
    :param window_start: "22:59:00"
    :param window_end: "23:00:00"
    返回 [price, dt] / None
    """
    if df.empty:
        return None
    df = df.copy()
    df["sec_of_day"] = df["dt"].dt.hour * 3600 + df["dt"].dt.minute * 60 + df["dt"].dt.second

    def hms2sec(hms_str):
        h, m, s = map(int, hms_str.split(":"))
        return h * 3600 + m * 60 + s
    s_start = hms2sec(window_start)
    s_end = hms2sec(window_end)

    mask = (df["sec_of_day"] >= s_start) & (df["sec_of_day"] <= s_end)
    sub = df[mask].copy()
    if sub.empty:
        return None

    # 核心：按dt降序，最新的排在最上面，取第一条
    sub = sub.sort_values("dt", ascending=False).reset_index(drop=True)
    best_row = sub.iloc[0]
    return [float(best_row["price"]), best_row["dt"]]

@_retry_on_lock()
def get_three_anchor_price(full_ts_code):
    df = read_db(full_ts_code, all_data=True)
    if df is None or df.empty:
        return {
            "price_23": None,
            "price_11": None,
            "price_15": None
        }

    res_23 = _pick_anchor_by_window(df, "22:59:00", "23:00:00")
    res_11 = _pick_anchor_by_window(df, "11:29:00", "11:30:00")
    res_15 = _pick_anchor_by_window(df, "14:59:00", "15:00:00")

    return {
        "price_23": res_23,
        "price_11": res_11,
        "price_15": res_15
    }


def manual_start_wal(db_folder_path:str = db_folder):
    for filename in os.listdir(db_folder_path):
        if filename.endswith(".db"):
            db_path = os.path.join(db_folder_path, filename)
            conn = sqlite3.connect(db_path)
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("PRAGMA synchronous = NORMAL;")
            result = conn.execute("PRAGMA journal_mode;").fetchone()
            print(f"{filename}: {result[0]}")
            conn.commit()
            conn.close()
    print("全部处理完成！")

# 统计期货品种的即时价格获取的完整性
@_retry_on_lock()
def check_db_missing_records(db_path: str = None, ts_code: str = None):
    """
    检查指定sqlite库中合约行情记录缺失统计
    :param db_path: 数据库完整路径，None则自动取固定单库 price_db.db
    :param ts_code: 指定合约代码如"m2611"，None则统计库内全部品种
    :return: dict 统计结果，每个品种包含：实际记录数、缺失记录条数、缺失时段列表
    """
    # 查询前强制刷内存缓存到磁盘，保证数据完整
    flush_remain_buffer()

    if db_path is None:
        db_path = FIXED_DB_PATH

    if not os.path.exists(db_path):
        print_context.print_context(f"数据库文件不存在：{db_path}")
        return {}

    interval_sec = shared_data.get_price_interval
    max_gap_ignore = 15 * 60  # 大于15分钟的间隔视为休市，不统计缺失
    result_summary = {}

    with sqlite3.connect(db_path, timeout=10) as conn:
        cur = conn.cursor()
        # 获取需要处理的ts_code列表
        if ts_code is not None:
            ts_list = [ts_code]
        else:
            cur.execute("SELECT DISTINCT ts_code FROM price_data")
            ts_rows = cur.fetchall()
            ts_list = [row[0] for row in ts_rows]

        for target_ts in ts_list:
            # 按时间升序读取该合约全部数据
            sql = """
                SELECT record_time, price
                FROM price_data
                WHERE ts_code = ?
                ORDER BY record_time ASC
            """
            df = pd.read_sql(sql, conn, params=(target_ts,))
            actual_count = len(df)
            if actual_count == 0:
                print_context.print_context(f"{target_ts}：库内无任何记录")
                result_summary[target_ts] = {
                    "actual_count": 0,
                    "missing_count": 0,
                    "missing_intervals": []
                }
                continue

            # 时间解析
            df["dt"] = pd.to_datetime(df["record_time"], format="%Y%m%d%H%M%S")
            missing_intervals = []
            missing_count = 0

            for i in range(1, actual_count):
                prev_dt = df["dt"].iloc[i-1]
                curr_dt = df["dt"].iloc[i]
                delta_sec = (curr_dt - prev_dt).total_seconds()

                # 判断规则
                if delta_sec <= interval_sec + 1:
                    # 间隔正常，无缺失
                    continue
                elif delta_sec > max_gap_ignore:
                    # 间隔超过15分钟：休市，跳过，不计缺失
                    continue
                else:
                    # 区间：> interval+1 且 <=15min，判定行情缺失
                    # 估算缺失条数
                    gap_record_num = int((delta_sec - interval_sec) / interval_sec)
                    missing_count += gap_record_num
                    missing_intervals.append({
                        "gap_start": prev_dt.strftime("%Y-%m-%d %H:%M:%S"),
                        "gap_end": curr_dt.strftime("%Y-%m-%d %H:%M:%S"),
                        "gap_seconds": round(delta_sec, 2),
                        "estimated_missing_records": gap_record_num
                    })

            result_summary[target_ts] = {
                "actual_count": actual_count,
                "missing_count": missing_count,
                "missing_intervals": missing_intervals
            }
            print_context.print_context(
                f"【{target_ts}】实际:{actual_count}条 | 估算缺失:{missing_count}条 | 缺失段:{len(missing_intervals)}处"
            )
    return result_summary

if __name__ == '__main__':
    # 常规读取（自动时段过滤）
    res = read_db(full_ts_code="m2701")
    print("==== 常规读取 ====")
    print(res)

    # 调试全量读取示例
    res_all = read_db("m2701", all_data=True)
    print("\n==== 全量读取总行数 ====")
    print(len(res_all) if res_all is not None else 0)

    # 获取锚点价格示例
    anchor_data = get_three_anchor_price("m2701")
    print("\n==== 三个锚点价格 ====")
    print(anchor_data)
