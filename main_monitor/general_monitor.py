# from public.shared_data import is_trade_period, is_trade_status, variables_rlock
# from time import sleep
# from public import shared_data
# from datetime import datetime
#
# def main_monitor():
#     while True:
#         if is_trade_period():
#             if not shared_data.lock_contract_and_set_lots_flag:
#                 print(f"[{datetime.now().strftime('%H:%M:%S')}]总监控线程正在开启：期货交易品种监控线程 - lock_contract_and_set_lots_thread")
#                 with variables_rlock:
#                     shared_data.lock_contract_and_set_lots_flag = True
#         else:
#             # print(f"[{datetime.now().strftime('%H:%M:%S')}]正在关闭线程 - lock_contract_and_set_lots_thread")
#             # with variables_rlock:
#             #     shared_data.lock_contract_and_set_lots_flag = False
#             pass
#         # sleep(5)