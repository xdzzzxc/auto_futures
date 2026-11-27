import random
import threading
import time
from datetime import datetime
from time import sleep
from typing import Tuple

import psutil
from pywinauto import Application, mouse
from pywinauto.controls.uiawrapper import UIAWrapper
from pywinauto.keyboard import send_keys

from public import shared_data
from public.close_ad_window import close_ad_windows
from public.shared_data import (simulate_input, click_position_ctrl, is_trade_period, is_trade_status)
from tools import unlock_mouse
from tools.play_alert import *
from tools.set_cloud_bills import set_cloud_bills

_ths_watchdog_ui_lock = threading.Lock()

ths_path = r"C:\同花顺期货通\bin\hexinlauncher.exe"

login_ctrl = {'期货户': (1663, 1019, 1697, 1035), '选择用户': (862, 502, 1045, 522),
              '模拟用户': (847, 538, 1077, 555), '国泰君安_CTP': (847, 563, 1047, 580),
              '期货密码': (862, 582, 1046, 602), '登录': (840, 647, 1080, 681),
              }
user_name_dict = {0: "模拟用户", 1: "期货用户"}
subwindow = None
ctrl_mapping = {}
# '条件单': (272, 988, 311, 1007, ""),
ths_common_ctrls_dict = {'用户名': (18, 721, 155, 738, "模拟交易 国泰君安"), '权益': (165, 719, 256, 739, "权益"),
                         '可用资金': (271, 719, 390, 739, "可用资金"), '商品锁': (287, 797, 303, 813, ""),
                         '期货代码': (214, 796, 286, 813, ""), '即时价格': (245, 836, 281, 853, ""),
                         '平仓': (458, 863, 490, 884, ""), '盈亏': (213, 923, 454, 962, "手 仓"),
                         '保证金': (213, 945, 426, 962, ""),
                         '买多': (243, 863, 275, 884, ""), '卖空': (350, 863, 382, 884, ""),
                         '手数': (321, 793, 413, 817, ""), '持仓': (534, 747, 574, 766, "")}

exchange_ctrl_dict = {"上期所": (), "大商所": (), "郑商所": (), "上能源": (), "广期所": ()}


def kill_ths_background_processes():
    """杀死同花顺残留 happ.exe / HDP.exe"""
    kill_list = {"happ.exe", "hdp.exe"}
    for p in psutil.process_iter(["name"]):
        try:
            p_name = p.info["name"].lower()
            if p_name in kill_list:
                print_context(f"🔪 发现同花顺残留进程: {p.info['name']} PID={p.pid}，准备终止")
                p.terminate()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    # 等待片刻，让进程退出
    sleep(0.8)
    # 强制兜底kill，如果terminate没杀掉
    for p in psutil.process_iter(["name"]):
        try:
            p_name = p.info["name"].lower()
            if p_name in kill_list:
                print_context(f"💥 强制杀死残留进程 {p.info['name']} PID={p.pid}")
                p.kill()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

def is_ths_process_exist() -> bool:
    """只识别主行情happ.exe，过滤hexinlauncher残留启动器"""
    for proc in psutil.process_iter(attrs=["name"]):
        name = proc.info.get("name", "")
        if name and name.lower() == "happ.exe":
            return True
    return False


def get_happ_pid():
    for proc in psutil.process_iter(attrs=["name", "pid"]):
        name = proc.info.get("name", "")
        if name and name.lower() == "happ.exe":
            return proc.info["pid"]
    return None


def is_win_valid(win) -> bool:
    """校验窗口有效性，失效清空全局缓存"""
    try:
        return win.exists(timeout=2)
    except Exception:
        shared_data.trade_window = None
        if hasattr(shared_data, "ths_common_control"):
            shared_data.ths_common_control = {}
        return False


def is_around_ctrl(target_value, checked_value, error_range=4):
    return abs(target_value - checked_value) <= error_range

def start_ths():
    """启动同花顺并自动完成全套登录，全程自动化无需人工操作"""
    try_counts = 0
    max_try_counts = 3
    Application(backend="uia").start(ths_path)
    print(f"已启动同花顺期货通，等待窗口加载 ------ [{datetime.now().strftime('%H:%M:%S')}]")
    sleep(5)
    while True:
        try_counts += 1
        print(f"\r第{try_counts}/{max_try_counts}次尝试连接窗口", flush=True, end="")
        if try_counts > max_try_counts:
            raise RuntimeError(f"连接同花顺窗口超时，已重试{max_try_counts}次，请检查程序是否正常启动")
        try:
            app = Application(backend="uia").connect(title_re=r".*同花顺期货通.*", timeout=10)
            ths_window = app.window(title_re=r".*同花顺期货通.*", control_type="Window")
            if ths_window.exists(timeout=10):
                shared_data.trade_window = ths_window
                ths_window.maximize()
                ths_window.set_focus()
                print(
                    f"\r第{try_counts}/{max_try_counts}次尝试连接窗口 - 连接成功 [{datetime.now().strftime('%H:%M:%S')}]\n")
                break
        except Exception as e:
            print(f"窗口未就绪，等待重试，异常信息：{str(e)}")
        sleep(1)
    return ths_window


def auto_login(ths_window):
    """
    纯登录逻辑，接收已连接好的主窗口
    无内嵌login函数，所有登录操作平铺写在本函数内
    软件已启动时，直接调用此函数即可，无需重复启动exe
    """
    # global subwindow
    close_ad_windows()  # 功能更强大，替换close_ad_windows()
    # 定位期货户按钮
    user_type_btn = ths_window.child_window(control_type='Button', title_re='期货户', visible_only=True, found_index=0)
    shared_data.login_control.clear()
    rect = user_type_btn.rectangle()
    shared_data.login_control['期货户'] = [user_type_btn, rect]
    print_context(f"user_type_btn.rectangle:{rect}")

    if not user_type_btn.is_enabled():
        restart_ths()
        ths_window = shared_data.trade_window
        ths_window.set_focus()
        ths_window.maximize()
        user_type_btn = ths_window.child_window(control_type='Button', title='期货户', visible_only=True, found_index=0)
        rect = user_type_btn.rectangle()
        shared_data.login_control.clear()
        shared_data.login_control['期货户'] = [user_type_btn, rect]
        print_context(f"user_type_btn.rectangle:{rect}")

    close_ad_windows()
    # 【改用屏幕坐标中心点击，绕过click_input阻塞】
    cx = (rect.left + rect.right) // 2
    cy = (rect.top + rect.bottom) // 2
    print_context(f"期货户按钮中心点击坐标：x={cx}, y={cy}")
    mouse.click(button='left', coords=(cx, cy))
    sleep(2)

    # 等待登录弹窗出现
    exist_flag = False
    max_wait = 15
    wait_cnt = 0
    # desktop = Desktop(backend="uia")
    subwindow = None
    while not exist_flag and wait_cnt < max_wait:
        # close_ad_windows()  # 每次循环都要清理一下广告弹窗
        try:
            subwindow = ths_window.child_window(title="同花顺期货通交易", control_type="Window")
            # subwindow = desktop.window(title_re=r".*同花顺期货通交易.*", control_type="Window", timeout=1)
            if subwindow.exists(timeout=0):
                exist_flag = True
                break
        except Exception:
            pass
        wait_cnt += 1
        sleep(1)
    if not exist_flag:
        raise RuntimeError("等待【同花顺期货通交易】登录窗口超时，未检测到弹窗")
    shared_data.login_control['登录窗口'] = [subwindow, subwindow.rectangle()]

    # 获取输入框
    edit_ctrls = ths_window.descendants(control_type='Edit')
    shared_data.login_control['选择用户'] = [edit_ctrls[0], edit_ctrls[0].rectangle()]
    shared_data.login_control['期货密码'] = [edit_ctrls[2], edit_ctrls[2].rectangle()]

    # 展开账号下拉列表
    shared_data.login_control['选择用户'][0].click_input()
    sleep(random.uniform(0.4, 0.6))

    # 账号文本控件
    user_type = subwindow.descendants(control_type='Text')
    shared_data.login_control['模拟交易'] = [user_type[0], user_type[0].rectangle()]
    shared_data.login_control['国泰君安'] = [user_type[1], user_type[1].rectangle()]
    login_btn = subwindow.child_window(title='登录')
    shared_data.login_control['登录'] = [login_btn, login_btn.rectangle()]

    # 平铺登录操作，不再嵌套内部login函数
    subwindow.set_focus()
    if shared_data.user_type == 0:
        # 模拟账户
        sleep(random.uniform(0.2, 0.5))
        shared_data.login_control['模拟交易'][0].click_input()
        sleep(random.uniform(0.2, 0.5))
    else:
        # 实盘国泰君安
        sleep(random.uniform(0.2, 0.5))
        shared_data.login_control['国泰君安'][0].click_input()
        sleep(random.uniform(0.2, 0.5))
        shared_data.login_control['期货密码'][0].set_text(os.environ.get("trade_password"))
    # 点击登录
    shared_data.login_control['登录'][0].click_input()


def restart_ths():
    try:
        app = Application(backend="uia").connect(title_re=r".*同花顺期货通.*")
        app.kill()
    except Exception:
        pass
    # 新增：清理hexinlauncher残留进程
    for proc in psutil.process_iter(attrs=["name"]):
        name = proc.info.get("name", "")
        if name and name.lower() == "hexinlauncher.exe":
            try:
                proc.kill()
            except:
                pass
    print("正在准备重启同花顺期货通应用程序 ······")
    # 冷却，释放端口，解决ConnectRefused
    sleep(1)
    # 清空全局缓存
    shared_data.trade_window = None
    if hasattr(shared_data, "ths_common_control"):
        shared_data.ths_common_control = {}
    window = start_ths()
    auto_login(ths_window=window)
    local_control()


# 主入口 check_ths_status 修复逻辑+补充打印启动状态、登录用户名
def check_ths_status():
    status_type = {0: "未启动同花顺软件", 1: "未登录期货用户", 2: "模拟用户", 3: "期货用户（国泰君安）"}
    # proc_running = is_ths_process_exist()
    happ_pid = get_happ_pid()
    # 先打印基础状态，登录账户后置获取，避免临时窗口识别失败
    print_context(f"正在检查[同花顺期货通]运行状态：{status_type}")
    print_context(f"软件进程启动状态：{'已启动' if happ_pid else '未启动'}")

    # 分支1：无同花顺进程，自动启动+自动登录
    if not happ_pid:
        print_context("检测：无同花顺进程，自动启动并完成登录流程")
        window = start_ths()
        auto_login(ths_window=window)
        local_control()
        return 0
    # 当判断同花顺软件已启动后的操作：只启动软件未登录用户；启动软件登录了用户。
    if happ_pid:
        # app = Application(backend="uia").connect(title_re=r".*同花顺期货通.*", timeout=10)
        app = Application(backend="uia").connect(process=happ_pid, timeout=5)
        # ths_window = app.window(title_re=r".*同花顺期货通.*", control_type="Window")
        ths_window = app.window(control_type="Window", visible_only=False)
        close_ad_windows()  # 关闭弹窗确保启动顺利进行
        #  这里是防止系统残留同花顺期货通后台程序干扰而设置的启动逻辑
        try:
            ths_window.set_focus()
            ths_window.maximize()
        except Exception:
            print("程序检测到系统后台还残留了同花顺期货通后台进程，正在将其销毁再重新启动同花顺期货通应用程序！")
            kill_ths_background_processes()
            start_ths()
            sleep(4)
            ths_window = app.window(control_type="Window")
            ths_window.wait("visible", timeout=5)
            shared_data.trade_window = ths_window
            ths_window.set_focus()
            ths_window.maximize()
        qhh_btn = ths_window.child_window(control_type='Button', title_re='期货户|期货用户')
        qhh_btn_enabled = qhh_btn.is_enabled()
        if qhh_btn_enabled:
            print(f"同花顺期货交易软件已正常启动，等待用户登录 ........ \n")
            auto_login(ths_window=ths_window)
            local_control()
            return 1
        if not qhh_btn_enabled:
            user_type = 0
            user_ctrl = ths_window.child_window(control_type="Button", title_re=r"模拟交易.*|国泰君安.*")
            user_ctrl_text = user_ctrl.window_text()
            if user_ctrl_text.startswith("国泰"):
                user_type = 1
            if user_type == shared_data.user_type:
                print_context(f"connect_ths.check_ths_status:已登录用户：{'模拟用户' if user_type==0 else '期货用户'}\n")
                local_control()
                return f"指定用户已登录：{'模拟用户' if user_type==0 else '期货用户'}！"
            else:
                print_context(f"正在重启同花顺期货通交易软件并切换用户：{'模拟用户' if user_type==0 else '期货用户'}\n")
                restart_ths()
                return f"正在重启并切换用户：{'模拟用户' if user_type==0 else '期货用户'}"


def local_control():
    missing_ctrls = 0  # 用来在定位完控件后统计检测未定位到的控件数量
    max_wait_sec = 30  # 控件定位轮询封顶时长（秒），超时后按现有逻辑继续，不抛异常
    try_count = 0
    scan_total_start = time.perf_counter()
    local_control_count = len(ths_common_ctrls_dict)
    ths_window = None
    none_count = 0
    global ctrl_mapping
    for key in ths_common_ctrls_dict.keys():
        ctrl_mapping[key] = None

    if not shared_data.trade_window or not is_win_valid(shared_data.trade_window):
        from pywinauto import Application, findwindows
        # 枚举所有匹配标题的UIA顶层元素
        elem_list = findwindows.find_elements(title_re=r".*同花顺期货通.*", backend="uia")
        # 过滤Chromium附属渲染窗口Chrome_WidgetWin_1
        real_elems = [e for e in elem_list if e.class_name != "Chrome_WidgetWin_1"]
        if len(real_elems) == 0:
            raise RuntimeError("找不到同花顺主窗口，请确认软件已打开")
        if len(real_elems) > 1:
            raise RuntimeError("仍然存在多个主窗口，无法选择")
        # 使用窗口句柄连接，不再使用title_re，消除二义性
        main_handle = real_elems[0].handle
        app = Application(backend="uia").connect(handle=main_handle, timeout=3)
        ths_window = app.window(handle=main_handle)
        ths_window.wait('visible', timeout=2)
        shared_data.trade_window = ths_window
        # ths_window = connect_ths()
        ths_window.set_focus()
        ths_window.maximize()
        # print_context(">>> 主窗口句柄连接成功，预留2s等待Chromium UIA树稳定")
        time.sleep(2.0)
    else:
        ths_window = shared_data.trade_window

    while time.perf_counter() - scan_total_start < max_wait_sec:
        # ========== 嵌入耗时统计 ==========
        scan_start = time.perf_counter()
        all_ctrls = ths_window.descendants()
        # 手动过滤可见控件（替代不存在的visible_only参数）
        all_ctrls = [c for c in all_ctrls if c.is_visible]
        scan_end = time.perf_counter()
        scan_cost = scan_end - scan_start
        print(f"\r> [扫描轮次{try_count+1}] descendants遍历耗时:{scan_cost:.3f}s, 读取控件总数:{len(all_ctrls)}", flush=True, end="")
        # ==================================

        for num, ctrl in enumerate(all_ctrls):
            try:
                rect = ctrl.rectangle()
                win_txt = ctrl.window_text()
                l, t, r, b = rect.left, rect.top, rect.right, rect.bottom
                rect_tuple = (l, t, r, b)
                # if is_around_ctrl(ths_common_ctrls_dict["条件单"][0], l) and is_around_ctrl(ths_common_ctrls_dict["条件单"][1], t):
                #     if ctrl_mapping['条件单'] is None:
                #         ctrl_mapping['条件单'] = [ctrl, rect_tuple, win_txt]
                _lots = ths_common_ctrls_dict["手数"]
                if (is_around_ctrl(_lots[0], l, error_range=12) and is_around_ctrl(_lots[1], t, error_range=12)
                        and is_around_ctrl(_lots[2], r, error_range=12) and is_around_ctrl(_lots[3], b, error_range=12)):
                    if ctrl_mapping['手数'] is None:
                        ctrl_mapping['手数'] = ctrl
                if all(key in win_txt for key in ["保证金", "每手"]):
                    if ctrl_mapping['保证金'] is None:
                        ctrl_mapping['保证金'] = ctrl
                if is_around_ctrl(ths_common_ctrls_dict["平仓"][0], l) and is_around_ctrl(ths_common_ctrls_dict["平仓"][1], t):
                    if ctrl_mapping['平仓'] is None:
                        ctrl_mapping['平仓'] = ctrl
                if any(key in win_txt for key in ["模拟交易", "国泰君安"]):
                    if ctrl_mapping['用户名'] is None:
                        ctrl_mapping['用户名'] = ctrl
                if "权益" in win_txt:
                    if ctrl_mapping['权益'] is None:
                        ctrl_mapping['权益'] = ctrl
                if "可用资金" in win_txt:
                    if ctrl_mapping['可用资金'] is None:
                        ctrl_mapping['可用资金'] = ctrl
                if is_around_ctrl(ths_common_ctrls_dict["买多"][0], l) and is_around_ctrl(ths_common_ctrls_dict["买多"][1], t):
                    if ctrl_mapping['买多'] is None:
                        ctrl_mapping['买多'] = ctrl
                if is_around_ctrl(ths_common_ctrls_dict["卖空"][0], l) and is_around_ctrl(ths_common_ctrls_dict["卖空"][1], t):
                    if ctrl_mapping['卖空'] is None:
                        ctrl_mapping['卖空'] = ctrl
                if is_around_ctrl(ths_common_ctrls_dict["商品锁"][0], l) and is_around_ctrl(ths_common_ctrls_dict["商品锁"][1], t):
                    if ctrl_mapping['商品锁'] is None:
                        ctrl_mapping['商品锁'] = ctrl
                if is_around_ctrl(ths_common_ctrls_dict["盈亏"][0], l) and is_around_ctrl(ths_common_ctrls_dict["盈亏"][1], t):
                    if ctrl_mapping['盈亏'] is None:
                        ctrl_mapping['盈亏'] = ctrl
                if is_around_ctrl(ths_common_ctrls_dict["期货代码"][0], l) and is_around_ctrl(ths_common_ctrls_dict["期货代码"][1], t):
                    if ctrl_mapping['期货代码'] is None:
                        child_edits = ctrl.children(control_type="Edit")
                        if len(child_edits) > 0:
                            real_edit = child_edits[0]
                            ctrl_mapping['期货代码'] = real_edit
                            print(f"ctrl.window_text():{ctrl.window_text()}")
                if is_around_ctrl(ths_common_ctrls_dict["即时价格"][0], l, error_range=15) and is_around_ctrl(ths_common_ctrls_dict["即时价格"][1], t):
                    if ctrl_mapping['即时价格'] is None:
                        ctrl_mapping['即时价格'] = ctrl
                if is_around_ctrl(ths_common_ctrls_dict["持仓"][0], l) and is_around_ctrl(ths_common_ctrls_dict["持仓"][1], t) and is_around_ctrl(ths_common_ctrls_dict["持仓"][2], r) and is_around_ctrl(ths_common_ctrls_dict["持仓"][3], b):
                    if ctrl_mapping['持仓'] is None:
                        ctrl_mapping['持仓'] = ctrl
            except Exception:
                continue

        none_count = sum(1 for v in ctrl_mapping.values() if v is None)
        if none_count == 0:
            print_context(f"\r >>>>>>>>>>>> 已准确定位到全部所需控件[{local_control_count}] <<<<<<<<<<<<")
            # 需求3：打印全部控件key列表
            ctrl_key_list = list(ctrl_mapping.keys())
            # print(f"全部控件名称列表：{ctrl_key_list}")
            break
        else:
            pass
        print(f"\r正在定位应用所需的控件：{local_control_count - none_count} - {[k for k, v in ctrl_mapping.items() if v is not None]}", flush=True, end="")
        try_count += 1
        sleep(0.3)

    # 轮询超时仍有控件未定位到时，打印缺失清单（不中断后续流程，沿用原有降级逻辑）
    still_missing = [k for k, v in ctrl_mapping.items() if v is None]
    if still_missing:
        elapsed_sec = round(time.perf_counter() - scan_total_start, 2)
        print_context(f"⚠️ 控件定位已达{max_wait_sec}秒封顶，仍未定位到：{still_missing}（已耗时{elapsed_sec}s）")
    print_context(f"【DEBUG-local_control结束】ctrl_mapping keys: {list(ctrl_mapping.keys())}\n{ctrl_mapping}")

    shared_data.ths_common_control = ctrl_mapping

    # 在期货代码框输入交易品种代码并锁定
    code_ctrl = shared_data.ths_common_control['期货代码']
    lock_ctrl = shared_data.ths_common_control["商品锁"]
    window = UIAWrapper(shared_data.trade_window.element_info)
    ts_code = shared_data.ts_code or list(shared_data.quote_list)[0]

    UI_CLICK_DELAY = 0.3  # 设定UI操作的时间间隔
    current_code = code_ctrl.window_text().strip()

    if current_code == ts_code:
        # 品种代码已经是目标代码，只保证锁定
        if code_ctrl.is_enabled():
            # 可编辑 = 未锁定，点击锁定
            lock_ctrl.click_input()
            sleep(UI_CLICK_DELAY)
            print_context(f"品种代码已是{ts_code}，已执行锁定操作")
        else:
            # 不可编辑 = 已锁定，无需操作
            print_context(f"品种代码已是{ts_code}，当前已锁定，跳过")
    else:
        # 代码不一致，需要修改品种代码
        if not code_ctrl.is_enabled():
            # 当前处于锁定状态，先解锁
            lock_ctrl.click_input()
            sleep(UI_CLICK_DELAY)
            print_context(f"代码框已锁定，执行解锁，准备输入{ts_code}")

        # 此时控件处于可编辑状态，输入目标品种代码
        simulate_input(ctrl=code_ctrl, window=window, value=ts_code)
        sleep(UI_CLICK_DELAY)
        print_context(f"已输入品种代码：{ts_code}")

        # 输入完成，强制锁定代码控件
        lock_ctrl.click_input()
        sleep(UI_CLICK_DELAY)
        print_context(f"您拟将交易的期货品种代码是：{ts_code}，程序已将其锁定，请在开盘或开市后再次确认！")

    # 设置期货品种的交易手数
    # lock_contract_and_set_lots_thread = threading.Thread(target=lock_contract_and_set_lots, name="MainMonitorThread", daemon=True)
    # lock_contract_and_set_lots_thread.start()



def set_loss_profit(param: dict = None):
    """
    设置云止损止盈保本单；内部函数封装单条设置逻辑，每条完整重新打开弹窗
    说明：持仓Tab常驻，坐标点击直接切入；但对应合约持仓行要等撮合成交才出现，保留60s轮询等待持仓行
    修复：移除超时自动撤单（云单设置等待 ≠ 委托超时）、参数None报错、多云单异常隔离、共享参数快照锁
    """
    set_mapping = {"云止损单": 0, "云止盈单": 1, "云保本单": 2}

    # 快照：加锁拷贝共享参数，防止遍历中途被trade线程修改
    with shared_data.dict_rlock:
        if param is None:
            param = shared_data.loss_profit_param.copy()
        else:
            param = param.copy()

    fut_code = shared_data.ts_code or shared_data.default_tscode
    # print_context(f"[set_loss_profit快照｜{fut_code}] raw param: {param}")

    # 清洗参数，规避 None>0 报错，统一判断语义
    with shared_data.dict_rlock:
        if param is None:
            param = shared_data.loss_profit_param.copy()
        else:
            param = param.copy()

    fut_code = shared_data.ts_code or shared_data.default_tscode
    # print_context(f"[set_loss_profit快照｜{fut_code}] raw param: {param}")

    # 清洗参数，规避 None>0 报错，统一判断语义
    todo_list = []  # 云单设置列表
    for drill_type, raw_val in param.items():
        val = None
        if raw_val is not None:
            try:
                val = float(raw_val)
            except (ValueError, TypeError):
                print_context(f"ℹ️ [{fut_code}] {drill_type} 数值非法，跳过设置，原始值={raw_val}")
                continue
        # 语义：不为None且>0才执行设置
        if val is not None and val > 0:
            todo_list.append((drill_type, val))
        else:
            print_context(f"ℹ️ [{fut_code}] 跳过[{drill_type}] 设置，设置值={val}")

    if not todo_list:
        print_context(f"[{fut_code}] 没有需要设置的云止损/止盈参数，直接返回")
        return

    # -------- 连接窗口 --------
    ths_window = None
    if shared_data.trade_window is not None and is_win_valid(shared_data.trade_window):
        ths_window = shared_data.trade_window
    else:
        ths_pid = get_happ_pid()
        if not ths_pid:
            print_context(f"❌ [{fut_code}] 找不到happ进程，无法设置云单")
            sound_warn()
            return
        app = Application(backend="uia").connect(process=ths_pid, timeout=10)
        ths_window = app.top_window()

    try:
        ths_window.set_focus()
        ths_window.maximize()
    except Exception as e:
        print_context(f"❌ [{fut_code}] 窗口激活异常：{str(e)}")
        sound_warn()
        return

    # 持仓面板常驻，仅一次坐标点击切到持仓Tab
    try:
        click_position_ctrl(rect_tuple=(534, 747, 574, 766))
        sleep(0.5)
        # print_context(f"[{fut_code}] ✅ 坐标点击持仓面板完成，开始等待成交后持仓行出现")
    except Exception as e:
        print_context(f"❌ [{fut_code}] 点击持仓坐标失败：{str(e)}")
        sound_warn()
        return

    area_left, area_top, area_w, area_h = 680, 794, 48, 17
    area_right = area_left + area_w
    area_bottom = area_top + area_h
    wait_total_sec = 60
    start_time = time.time()
    target_ctrl = None
    found = False

    # 保留轮询：等待撮合成交，持仓行控件出现
    # print_context(f"[{fut_code}] 等待成交持仓行控件，区域({area_left},{area_top}, {area_right}, {area_bottom})，最长等待{wait_total_sec}s...")
    while time.time() - start_time < wait_total_sec:
        try:
            all_ctrls = ths_window.descendants()
            for ctrl in all_ctrls:
                try:
                    rect = ctrl.rectangle()
                    ctrl_in_area = (
                            area_left <= rect.left <= area_right
                            and area_top <= rect.top <= area_bottom
                    )
                    if not ctrl_in_area:
                        continue
                    ctrl_text = ctrl.window_text().strip().lower()
                    if fut_code.lower() in ctrl_text:
                        target_ctrl = ctrl
                        found = True
                        break
                except Exception:
                    continue
            if found:
                break
        except Exception as e:
            print_context(f"检索控件异常: {str(e)}")
        time.sleep(0.8)

    if not found or target_ctrl is None:
        sound_warn()
        # 重点改动：这里不再调用 cancel_trade()！
        print_context(f"❌ [{fut_code}] 等待持仓行超时{wait_total_sec}s，未找到合约持仓行，放弃本次云止损止盈设置！")
        return

    # print_context(f"[{fut_code}] ✅ 成功定位持仓行控件，文本：{target_ctrl.window_text()}，继续设置云单")

    # 每条云单独立捕获异常，互不干扰
    # 解除鼠标锁定，开始设置云单
    unlock_mouse()
    ths_window.set_focus()
    ths_window.maximize()
    for item in todo_list:
        drill_type, set_val = item
        try:
            set_cloud_bills(cloud_type=set_mapping[drill_type], set_value=set_val)
            print_context(f"✅成功设置[{fut_code}] {drill_type}: {set_val} --- {datetime.now().strftime('%H:%M:%S')}")
        except Exception as e:
            print_context(f"❌ [{fut_code}] 设置{drill_type}异常：{repr(e)}")
            sound_warn()
            continue


def ths_pre_check_thread():
    """
    开市预检线程（main.py开启子线程运行）
    预检时间窗口：开盘前5分钟的1分钟区间，窗口内20s一轮探测登录状态
    窗口列表：08:55,10:25,13:25,20:55
    断线判断：happ丢失 / 期货户按钮is_enabled()=True / 控件读取异常 → 断线，执行check_ths_status
    状态写入 shared_data.check_ths_status_flag
    """
    # 预检窗口 (时,分)，每个窗口是 HH:MM:00 ~ HH:MM:59
    check_time_list = [
        (8, 59),
        (10, 29),
        (13, 29),
        (20, 59)
    ]
    # 标记：当前时段是否已经执行过恢复，防止一分钟内多次触发check_ths_status
    session_done = set()

    while True:
        now = datetime.now()
        hh = now.hour
        mm = now.minute
        today = now.date()

        in_check_window = False
        session_key = None
        for t_hh, t_mm in check_time_list:
            if hh == t_hh and mm == t_mm:
                in_check_window = True
                session_key = (today, t_hh, t_mm)
                break

        if not in_check_window or session_key is None:
            # 不在预检窗口，长休眠，不扫UI
            time.sleep(5)
            continue

        # ========== 进入预检窗口，20s一轮检测 ==========
        try:
            happ_pid = get_happ_pid()
            with shared_data.ctrl_rlock:
                if not happ_pid:
                    shared_data.check_ths_status_flag = False
                    print_context(f"[{datetime.now().strftime('%H:%M:%S')}] 程序内测：无happ进程，同花顺未运行，执行启动登录")
                    if session_key not in session_done:
                        check_ths_status()
                        session_done.add(session_key)
                else:
                    app = Application(backend="uia").connect(process=happ_pid, timeout=5)
                    ths_window = app.window(control_type="Window", visible_only=False, found_index=0)
                    close_ad_windows()
                    qhh_btn = ths_window.child_window(control_type="Button", title_re="期货户|期货用户")
                    is_disconnect = qhh_btn.is_enabled()
                    if is_disconnect:
                        shared_data.check_ths_status_flag = False
                        print_context(f"[{datetime.now().strftime('%H:%M:%S')}] 程序内测：已掉线，正在执行重新登录用户......")
                        if session_key not in session_done:
                            check_ths_status()
                            session_done.add(session_key)
                    else:
                        shared_data.check_ths_status_flag = True
                        print_context(f"[{datetime.now().strftime('%H:%M:%S')}] 程序内测 ✅ 用户状态正常")
            # 清理过期标记（跨天）
            session_done = {k for k in session_done if k[0] == today}
        except Exception as e:
            shared_data.check_ths_status_flag = False
            print_context(f"[ths_pre_check] 探测控件异常 {repr(e)}，判定断线")
            if session_key not in session_done:
                with shared_data.ctrl_rlock:
                    check_ths_status()
                session_done.add(session_key)

        # 窗口内固定10s轮询间隔
        time.sleep(10)

def local_special_ctrl(window=None):
    if window is None:
        with shared_data.ctrl_rlock:
            window = shared_data.trade_window
    if window is None:
        print_context("没有找到同花顺期货通交易主窗口，程序功能中断！")
        return
    ctrl = window.descendants(control_type="Text", title="全平")
    for k, item in enumerate(ctrl):
        print(f"{k}: {item.window_text()} > {item.rectangle()}")

def local_single_ctrl(ctrl_name: str, max_time: float = 10.0) -> UIAWrapper | None:
    ths_window = shared_data.trade_window
    if ths_window is None:
        local_control()
        ths_window = shared_data.trade_window

    if ctrl_name not in ths_common_ctrls_dict:
        print_context(f"控件配置不存在：{ctrl_name}")
        return None

    cfg: Tuple[int, int, int, int, str] = ths_common_ctrls_dict[ctrl_name]
    start_time = time.perf_counter()
    next_run = start_time

    with shared_data.ctrl_rlock:
        # 缓存命中校验
        if ctrl_name in ctrl_mapping and ctrl_mapping[ctrl_name] is not None:
            try:
                c = ctrl_mapping[ctrl_name]
                if c.is_visible:
                    return c
            except Exception:
                print_context(f"缓存控件已失效，程序准备重新定位查找 - {ctrl_name}")
                ctrl_mapping[ctrl_name] = None

    while True:
        now = time.perf_counter()
        if now - start_time >= max_time:
            print_context(f"查找 {ctrl_name} 超时")
            with shared_data.ctrl_rlock:
                ctrl_mapping[ctrl_name] = None
            break

        all_ctrls = ths_window.descendants()
        all_ctrls = [c for c in all_ctrls if c.is_visible]

        for ctrl in all_ctrls:
            try:
                rect = ctrl.rectangle()
                l, t, r, b = rect.left, rect.top, rect.right, rect.bottom
                # 四边坐标容错匹配
                if (is_around_ctrl(cfg[0], l) and is_around_ctrl(cfg[1], t)
                        and is_around_ctrl(cfg[2], r) and is_around_ctrl(cfg[3], b)):
                    # 期货代码特殊处理：取内部Edit子输入框
                    if ctrl_name == "期货代码":
                        child_edits = ctrl.children(control_type="Edit")
                        if child_edits:
                            edit_ctrl = child_edits[0]
                            with shared_data.ctrl_rlock:
                                ctrl_mapping[ctrl_name] = edit_ctrl
                            return edit_ctrl
                    # 普通控件直接缓存返回
                    with shared_data.ctrl_rlock:
                        ctrl_mapping[ctrl_name] = ctrl
                    return ctrl
            except Exception:
                continue

        next_run += 0.5
        time.sleep(max(0.0, next_run - time.perf_counter()))

    return None

def set_lots():
    window = shared_data.trade_window
    lot_ctrl = ctrl_mapping.get("手数")
    if lot_ctrl is None:
        print_context(f"⚠️[set_lots] ctrl_mapping 找不到【手数】控件，跳过UI填充，仅内存生效")
        return
    fut_ctrl = lot_ctrl

    code_ctrl = ctrl_mapping.get("期货代码")
    ui_code = ""
    if code_ctrl is not None:
        try:
            ui_code = code_ctrl.window_text().strip()
        except Exception:
            ui_code = ""
    with shared_data.variables_rlock:
        if ui_code:
            shared_data.ts_code = ui_code
    ts_code = shared_data.ts_code
    print(f"\r[set_lots DEBUG] 界面读到期货代码（控件 - {ts_code}，今日主交易期货合约代码 - {shared_data.ts_code}", flush=True, end="")

    if not ts_code or len(ts_code) < 4:
        print_context(f"[set_lots DEBUG] 合约代码异常：{ts_code}")
        return

    pure_code = ts_code[:-4].lower()
    prefix = ""
    if pure_code.startswith("ma"):
        prefix = "ma"
    else:
        prefix = pure_code[0]

    min_lots = shared_data.default_lots_dict.get(prefix, 1)
    input_lot_size = shared_data.lot_size
    fut_lots = max(input_lot_size, min_lots)

    if fut_lots < 1 or fut_lots > 10:
        print_context(f"[set_lots DEBUG] 计算后手数 {fut_lots} 超出范围，跳过设置")
        return

    # 读取UI上现在的手数
    try:
        ui_lot_str = fut_ctrl.window_text().strip()
        ui_lot = int(ui_lot_str)
    except Exception:
        print_context(f"[set_lots DEBUG] 读取界面手数失败，准备重新设置")
        ui_lot = None

    with shared_data.dict_rlock:
        shared_data.tscode_lots_dict[ts_code] = fut_lots
        old_cache_val = shared_data.tscode_lots_dict.get(ts_code)

    # print_context(f"[set_lots DEBUG] 前缀:{prefix} 品种最小手数:{min_lots} 人工输入lot_size:{input_lot_size} 最终设置:{fut_lots}")

    # 核心判断：UI手数和目标不一致才输入
    if ui_lot == fut_lots:
        # print_context(f"[set_lots DEBUG] UI手数已经是 {fut_lots}，无需操作，跳过输入")
        return

    print_context(f"[set_lots DEBUG] 准备输入 {fut_lots} 手")
    simulate_input(ctrl=fut_ctrl, window=window, value=str(fut_lots))
    fut_ctrl.type_keys("{ENTER}")
    time.sleep(0.2)

    print_context(f"[set_lots DEBUG] 今日期货交易目标：{ts_code} -> {fut_lots}手！")



# def lock_contract_and_set_lots():
#     """
#     永久常驻while True，flag只控制是否执行合约看护逻辑
#     flag=False 时休眠，不退出线程；flag=True 全天候校验合约，不一致就修正，保证和 shared_data.ts_code 对齐
#     每5s一轮，自动对齐 shared_data.ts_code
#     """
#     interval = 5
#     # print_context("合约看护循环【永久常驻｜全天候校验】启动")
#     while True:
#         # 仅 flag 关闭才休眠；去掉非交易时段判断，全天候校验
#         if not shared_data.lock_contract_and_set_lots_flag:
#             print_context("合约看护：flag关闭，休眠")
#             time.sleep(interval)
#             continue
#
#         # ========== 开启看护逻辑（全天候执行） ==========
#         try:
#             with shared_data.ctrl_rlock:
#                 fut_edit_ctrl = shared_data.ths_common_control.get("期货代码", None)
#                 lock_btn_ctrl = shared_data.ths_common_control.get("商品锁", None)
#                 lots_ctrl = shared_data.ths_common_control.get("手数", None)
#         except Exception:
#             print_context("lock_contract_and_set_lots：控件定位失败")
#             continue
#
#         target_ts_code = shared_data.ts_code.strip().lower()
#         try:
#             ui_code = fut_edit_ctrl.window_text().strip().lower()
#             if ui_code != target_ts_code:
#                 print_context(f"⚠️ 合约不一致，UI:{ui_code} 目标:{target_ts_code}，切换为今日交易品种代码 {target_ts_code}")
#                 # 解锁：统一不管当前是否enabled，都尝试解锁（兼容UI状态滞后）
#                 # 先解锁，等待启用
#                 lock_btn_ctrl.click_input()
#                 t0 = time.perf_counter()
#                 unlock_ok = False
#                 while time.perf_counter() - t0 < 2.0:
#                     if fut_edit_ctrl.is_enabled():
#                         unlock_ok = True
#                         break
#                     time.sleep(0.15)
#                 if not unlock_ok:
#                     print_context("解锁失败，本轮跳过")
#                     time.sleep(0.2)
#                     continue
#
#                 # 填写合约：优先set_text，失败 fallback 按键输入
#                 write_success = False
#                 try:
#                     fut_edit_ctrl.set_text(target_ts_code)
#                     time.sleep(0.35)
#                 except Exception as e:
#                     print_context("set_text()方法失败，改用模拟方式输入！")
#                     fut_edit_ctrl.click_input()
#                     send_keys("^a")
#                     time.sleep(0.12)
#                     send_keys("{BACKSPACE}")
#                     time.sleep(0.12)
#                     fut_edit_ctrl.type_keys(target_ts_code)
#                     time.sleep(0.7)
#
#                 # 重读校验，增加一次重试读取（应对UIA缓存）
#                 for _ in range(3):
#                     new_ui_code = fut_edit_ctrl.window_text().strip().upper()
#                     if new_ui_code == target_ts_code:
#                         write_success = True
#                         break
#                     time.sleep(0.2)
#
#                 if not write_success:
#                     print_context(f"合约写入校验失败，UI读到:{new_ui_code}")
#                     time.sleep(interval)
#                     continue
#
#                 # 上锁并确认锁定
#                 lock_btn_ctrl.click_input()
#                 t0 = time.perf_counter()
#                 lock_ok = False
#                 while time.perf_counter() - t0 < 2.0:
#                     if not fut_edit_ctrl.is_enabled():
#                         lock_ok = True
#                         break
#                     time.sleep(0.15)
#                 if lock_ok:
#                     print_context(f"✅ {target_ts_code} 锁定成功")
#                 else:
#                     print_context("⚠️ 上锁校验未通过")
#
#             # 合约一致，自动执行手数设置
#             set_lots()
#
#         except Exception as e:
#             print_context(f"lock_contract_and_set_lots 异常：{repr(e)}")
#
#         time.sleep(interval)




if __name__ == '__main__':
    local_control()
    local_single_ctrl(ctrl_name="全平")


