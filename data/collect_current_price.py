from datetime import datetime
from public import shared_data
from public.print_context import print_context
from public.shared_data import ctrl_rlock, set_lots
from data.db_price import batch_write_price
import re, time
from time import sleep
from public.shared_data import click_control

# 取消时间间隔判断，固定满100条入库
BUFFER_MAX_NUM_NORMAL = 200
# BUFFER_MAX_NUM_EARLY = 3  # 开盘前5分钟阈值：3条

def get_current_price(ts_code=None):
    from public.shared_data import simulate_input
    price_patten = re.compile(r"^\d+\.\d+$|^\d+$")
    is_printed = False

    # 锁定读取控件句柄
    with ctrl_rlock:
        code_ctrl = shared_data.ths_common_control['期货代码']
        lock_ctrl = shared_data.ths_common_control["商品锁"]
        yk_ctrl = shared_data.ths_common_control["盈亏"]
    window = shared_data.trade_window

    # 内部工具函数：实时获取界面当前合约
    def get_ui_contract():
        with ctrl_rlock:
            new_ts_code = code_ctrl.window_text().strip().lower()
            shared_data.ts_code = new_ts_code if new_ts_code else ts_code
            return new_ts_code

    # 初始化界面合约
    current_ui_code = get_ui_contract()
    if not current_ui_code:
        default_code = ts_code if ts_code else shared_data.ts_code if shared_data.ts_code else shared_data.default_tscode
        if lock_ctrl.is_enabled():
            simulate_input(code_ctrl, window, default_code)
            lock_ctrl.click_input()
        else:
            lock_ctrl.click_input()
            simulate_input(code_ctrl, window, default_code)
            lock_ctrl.click_input()
        current_ui_code = get_ui_contract()

    # 主采集循环，每 get_price_interval(5秒) 读取一次价格
    while True:
        new_ui_code = get_ui_contract()
        # 将公共模块中的ts_code赋值为目前展示的合约代码,并确保自动准确回溯交易手数
        with shared_data.variables_rlock:
            shared_data.ts_code = new_ui_code
        # 检测合约切换：强制落库所有缓存数据
        if new_ui_code and new_ui_code != current_ui_code:
            with shared_data.variables_rlock:
                shared_data.set_lots_flag = True
            with shared_data.buffer_lock:
                cache_data = shared_data.price_buffer.copy()
                shared_data.price_buffer.clear()
            if cache_data:
                batch_write_price(cache_data)

                print_context(f"[{datetime.now()}] 合约切换 {current_ui_code} → {new_ui_code}(shared_data.ts_code:{shared_data.ts_code})，强制入库{len(cache_data)}条")
            current_ui_code = new_ui_code
            with shared_data.variables_rlock:
                shared_data.ts_code = new_ui_code
            sleep(0.8)
            if shared_data.set_lots_flag:
                set_lots()  # 合约切换后更新对应合约的手数值
                shared_data.set_lots_flag = False


        # 非交易时间仅打印日志
        if not shared_data.is_trade_period():
            if shared_data.set_lots_flag:
                set_lots()  # 合约切换后更新对应合约的手数
                shared_data.set_lots_flag = False
            if not is_printed:
                
                print(f"\r[{datetime.now().strftime('%H:%M:%S')}] 非交易时段，当前界面合约：{current_ui_code} "
                      f"交易简讯：{yk_ctrl.window_text()}", flush=True, end='')

                is_printed = True
            sleep(1)
            continue
        is_printed = False

        date_str = datetime.now().strftime("%Y%m%d%H%M%S")
        write_batch = None
        try:
            # 读取价格控件
            with shared_data.ctrl_rlock:
                price_ctrl = shared_data.ths_common_control['即时价格']
                price_text = price_ctrl.window_text().strip()
            # 价格格式校验
            if not price_text or not price_patten.match(price_text):
                print(f"[{datetime.now().strftime('%H:%M:%S')}]程序出错，没有正确读取同花顺交易窗口中的即时价格！", flush=True, end='')
                sleep(0.2)
                continue
            # 记录：时间、价格、界面实时合约
            row = [date_str, price_text, current_ui_code.lower()]
            # 写入内存缓冲区
            with shared_data.buffer_lock:
                shared_data.price_buffer.append(row)
                # # 按当前时段阈值入库：开盘前5分钟=3条，其余=100条
                if len(shared_data.price_buffer) >= BUFFER_MAX_NUM_NORMAL:
                    write_batch = shared_data.price_buffer.copy()
                    shared_data.price_buffer.clear()
            # 执行批量写入
            if write_batch:
                batch_write_price(write_batch)
                print_context(f"[{datetime.now().strftime('%H:%M:%S')}] 缓存满{BUFFER_MAX_NUM_NORMAL}条，批量入库，共{len(write_batch)}条")
        except Exception:
            sleep(0.2)
            continue
        # 读取一次价格的时间间隔，由shared_data.get_price_interval确定
        sleep(shared_data.get_price_interval)

if __name__ == "__main__":
    print("交易状态：", shared_data.is_trade_period())
    get_current_price("m2701")