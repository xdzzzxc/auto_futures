from ruamel.yaml import YAML
import os

yaml = YAML()
yaml.preserve_quotes = True
yaml.indent(mapping=2, sequence=2, offset=0)
yaml.width = 4096

fp = r"E:\auto_futures\yaml\cfg_pool.yaml"

with open(fp, "r", encoding="utf-8") as f:
    root = yaml.load(f) or {}

print("修改前：", root["temp_params"]["trade_future_code"])
root["temp_params"]["trade_future_code"] = "au2701"

with open(fp, "w", encoding="utf-8") as f:
    yaml.dump(root, f)

# 再读回来验证
with open(fp, "r", encoding="utf-8") as f:
    root2 = yaml.load(f)
print("修改后：", root2["temp_params"]["trade_future_code"])
