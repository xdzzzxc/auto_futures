import re

file_path = r"E:\auto_futures\yaml\cfg_pool.yaml"
# 全角空格 \u3000 、不间断空格 \u00a0
bad_space_chars = ["\u3000", "\u00a0"]

with open(file_path, "r", encoding="utf-8") as f:
    lines = f.readlines()

for line_no, line in enumerate(lines, start=1):
    for c in bad_space_chars:
        if c in line:
            print(f"【第{line_no}行】发现异常空白字符！")
            print(repr(line))
            break