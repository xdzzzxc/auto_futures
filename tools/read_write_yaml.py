from functools import lru_cache
from typing import Optional
from ruamel.yaml import YAML
from public.shared_data import *
import os
from public.shared_data import get_data_cache_dir

# 不要用typ="safe"！保留原生ruamel
yaml = YAML()
yaml.preserve_quotes = True
yaml.indent(mapping=2, sequence=2, offset=0)
yaml.width = 4096

_BASE_DIR = get_data_cache_dir(folder=1)
YAML_DIR = os.path.join(get_data_cache_dir(folder=1), "yaml")
print("YAML_DIR =", YAML_DIR)
common_strategy_path = os.path.join(YAML_DIR, "cfg_pool.yaml")
print("common_strategy_path =", common_strategy_path)


@lru_cache(maxsize=256)
def get_valid_strategy_path(fut_code: str = None):
    if fut_code is None:
        print_context("合约代码无效！")
        return None
    prefix = fut_code[:-4]
    ts_strategy_path = os.path.join(YAML_DIR, f"{prefix}_cfg_pool.yaml")
    print(f"[路径判断] 尝试品种独立文件：{ts_strategy_path}")
    if os.path.exists(ts_strategy_path):
        print(f"[路径选中] 使用品种独立yaml")
        return ts_strategy_path
    else:
        if os.path.exists(common_strategy_path):
            print(f"[路径选中] 使用公共cfg_pool.yaml")
            return common_strategy_path
        else:
            return None


def read_yaml(fut_code: str = None, node: str = "temp_params") -> Optional[dict]:

    if fut_code is None:
        print("[read_yaml] 缺少有效的合约代码！")
        return None
    yaml_file_path = get_valid_strategy_path(fut_code)
    if yaml_file_path is None:
        print("[read_yaml] 策略文件路径不存在")
        return None
    try:
        with open(yaml_file_path, "r", encoding="utf-8") as f:
            root_data = yaml.load(f)
        if root_data is None:
            return None
        if node not in root_data:
            return None
        return dict(root_data[node])
    except Exception as e:
        print(f"[read_yaml err] {yaml_file_path}: {e}")
        return None

def write_yaml(fut_code: str=None, node: str = "temp_params") -> bool:
    # 【警告】依赖全局变量，多线程不安全！仅应急使用
    fut_code = ts_code if fut_code is None else fut_code
    if fut_code is None:
        print("[write_yaml] 缺少有效的合约代码！")
        return False
    yaml_file_path = get_valid_strategy_path(fut_code)
    print(f"[write_yaml] 目标写入文件：{yaml_file_path}")
    if yaml_file_path is None:
        print("[write_yaml] 策略文件路径为空")
        return False
    try:
        with open(yaml_file_path, "r", encoding="utf-8") as f:
            root_data = yaml.load(f) or {}

        if node not in root_data:
            root_data[node] = {}
        sub_node = root_data[node]

        sub_node["temp_profit"] = pre_profit
        sub_node["temp_loss"] = pre_loss
        sub_node["valid_trade_interval"] = valid_trade_interval
        sub_node["trading_future_code"] = fut_code
        sub_node["temp_lots"] = tscode_lots_dict.get(fut_code, default_lots_dict.get(fut_code[:-4], 1))
        sub_node["temp_direction"] = direction
        sub_node["temp_get_price_interval"] = get_price_interval

        from ruamel.yaml.comments import CommentedMap
        new_sub = CommentedMap(sub_node)
        root_data[node] = new_sub

        print(f"[write_yaml] 准备写入：{new_sub}")

        with open(yaml_file_path, "w", encoding="utf-8") as f:
            yaml.dump(root_data, f)
            f.flush()
            os.fsync(f.fileno())

        get_valid_strategy_path.cache_clear()

        # 校验
        check_data = read_yaml(fut_code=fut_code, node=node)
        if check_data is None:
            print("[警告] 写入后读取节点失败！")
            return False
        check_ok = True
        check_keys = ["temp_profit", "temp_loss", "valid_trade_interval", "trading_future_code", "temp_lots", "temp_direction", "temp_get_price_interval"]
        for k in check_keys:
            if check_data.get(k) != new_sub.get(k):
                print(f"[校验失败] {k} 目标值:{new_sub.get(k)} 磁盘值:{check_data.get(k)}")
                check_ok = False
        if not check_ok:
            return False
        print("[write_yaml] 全部字段校验通过")
        return True

    except Exception as e:
        print(f"[write_yaml err] {yaml_file_path}: {e}")
        import traceback
        traceback.print_exc()
        return False




if __name__ == '__main__':
    # res = get_valid_strategy_path("m2701")
    # print(f"正在使用的策略文件：{res}")
    # res = read_yaml(fut_code="m2701", node="temp_params")
    # print("读取temp_params：", res)
    # print(type(res))
    ok = write_yaml(fut_code="m2701")

