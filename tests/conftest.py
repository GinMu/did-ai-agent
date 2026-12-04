"""测试一律用确定性假模型:不读开发者 .env 里的真实 provider 配置。"""

import os

os.environ["DID_AI_PLANNER"] = "fake"
os.environ["DID_AI_MODEL"] = ""
# 测试不落盘:每个进程一份内存 checkpointer(需要持久化的用例自己建 sqlite 运行时)
os.environ["DID_AI_CHECKPOINT_BACKEND"] = "memory"
