#!/bin/bash
# 停桥窗口：evolve 记忆治理 + 桥重启（一次性执行，尽量缩短停机）
#
# 背景（2026-12-07）：
# - evolve 记忆库有 93 条活记录 project 为空 → 按 dsh-evolve 的可见性规则，
#   空 project = "从每个项目都可见"，这是意外的全局继承。
# - 其中 73 条已判定归属（71 条来自旧映射 + 2 条判定为 stock-selector-v2）；
#   剩下 20 条是 scope=user（用户级记忆，空 project 是**正确**语义，不动）。
# - memoryMaxChars 实配 80000，confirmed 记忆 114,177 字符 = 143%。
#
# 为什么必须停桥：插件在内存里持有整份 store，直接改 JSON 对运行中的进程不可见，
# 且下一次 memory 写入会用内存副本覆盖文件（脚本 docstring 记的 2026-12-06 实测）。
#
# 用法：
#   systemd-run --unit=dsh-bridge-window-XXXX --on-active=5s \
#     /root/project/workspace/cognitive-investor/scripts/dsh_stop_bridge_window.sh
#
# 回滚：
#   - project 回填：python3 scripts/v3_memory_rescope.py --restore
#   - 桥：systemctl restart dsh-bridge（配置是纯 YAML 改动，可手工回退）

set -euo pipefail

STORE=/root/.dsh/storages/evolve_memory.json
PROFILE=/root/.dsh/profiles/feishu/cordis.patch.yml
CI=/root/project/workspace/cognitive-investor
MAP=/root/.dsh/backups/rescope_map_20261207.json

echo "=== [1/5] 停桥 ==="
systemctl stop dsh-bridge
sleep 3
systemctl show dsh-bridge -p ActiveState -p MainPID

echo "=== [2/5] 备份 ==="
cp -v "$STORE" "$STORE.bak.window.$(date +%Y%m%dT%H%M%S)"
cp -v "$PROFILE" "$PROFILE.bak.window.$(date +%Y%m%dT%H%M%S)"

echo "=== [3/5] project 回填（73 条）==="
python3 "$CI/scripts/v3_memory_rescope.py" --map "$MAP"

echo "=== [4/5] memoryMaxChars 对齐实际用量 ==="
python3 - <<'PY'
import json, re, pathlib
from datetime import datetime

store = pathlib.Path('/root/.dsh/storages/evolve_memory.json')
profile = pathlib.Path('/root/.dsh/profiles/feishu/cordis.patch.yml')

data = json.loads(store.read_text(encoding='utf-8'))
recs = data['tables']['records']
if isinstance(recs, dict):
    recs = list(recs.values())

def is_pending(r):
    return 'pending' in (r.get('tags') or [])

def is_tomb(r):
    return any('tombstone' in str(t) for t in (r.get('tags') or []))

confirmed = [r for r in recs
             if not r.get('forgottenAt') and not is_pending(r) and not is_tomb(r)]
chars = sum(len(r.get('content') or '') for r in confirmed)
print(f'confirmed 记忆：{len(confirmed)} 条 / {chars} 字符')

# dsh-learning 的 activeMaxChars=120000 是"退役阈值"（超了就退役低价值的）。
# evolve 的 memoryMaxChars 是"预算上限"（超了不自动删，只报候选）。
# 两套语义不同：这里取一个既能容纳现状、又不至于让注入失控的值。
# 取 confirmed 现状向上取整到 4 万的倍数，并留 15% 余量。
target = int((chars * 1.15) // 40000 + 1) * 40000
print(f'目标 memoryMaxChars：{target}（现状 {chars} × 1.15，向上取整到 4 万倍数）')

text = profile.read_text(encoding='utf-8')
new_text, n = re.subn(r'(memoryMaxChars:\s*)\d+', rf'\g<1>{target}', text, count=1)
if n != 1:
    raise SystemExit(f'memoryMaxChars 替换失败（替换了 {n} 处）')
profile.write_text(new_text, encoding='utf-8')
print(f'已写入 profile：memoryMaxChars={target}')
PY

echo "=== [5/5] 起桥 ==="
systemctl start dsh-bridge
sleep 18
systemctl show dsh-bridge -p ActiveState -p MainPID -p NRestarts
echo "--- 插件加载确认 ---"
journalctl -u dsh-bridge --since "-1 min" --no-pager | grep -i "injection-dedupe\|bridge up" | tail -5
echo "=== 完成 ==="
