"""fixtures.py —— 规则自检夹具（防线三的「规则自检」）。

每条规则 ≥3 个正样本（应命中）与 ≥3 个负样本（不应命中）。
元组：(规则号, 应否命中, 角色, 相对路径, 文本)
"""

from .core import today

RULES = ("R1", "R2", "R3", "R4", "R5", "R6", "R7", "R8")
LONG = "这是一段有实质内容的说明文字，用来证明正文长度足够。" * 4  # 约 100 字，≥ 80


def doc(body="结论：提交信息用中文，格式固定。", **over):
    fm = {
        "id": "01J5Z3K9X2M7Q8R4T6V1W0Y3ZA",
        "scope": "global",
        "kind": "preference",
        "verified_at": today(),
        "ttl_days": 180,
        "version": 1,
        "owner_lease": "",
        "source": "user",
    }
    for k, v in over.items():
        if v is None:
            fm.pop(k, None)
        else:
            fm[k] = v
    head = "\n".join(f"{k}: {v}" for k, v in fm.items())
    return f"---\n{head}\n---\n{body}\n"


M = "memory/fx.md"
K = "knowledge/fx.md"

CASES = [
    # R1 路径越界
    ("R1", True, "agent", "random/x.md", doc()),
    ("R1", True, "agent", "docs/notes.md", doc()),
    ("R1", True, "agent", "archive/old.md", doc()),
    ("R1", False, "agent", M, doc()),
    ("R1", False, "agent", K, doc()),
    ("R1", False, "curator", "archive/old.md", doc()),
    # R2 状态词
    ("R2", True, "agent", M, doc("本功能待上线，发布前再确认。")),
    ("R2", True, "agent", M, doc("这一项等验收后再关闭。")),
    ("R2", True, "agent", M, doc("迁移任务进行中，等待下一步。")),
    ("R2", False, "agent", M, doc("提交信息用中文，格式固定。")),
    ("R2", False, "agent", M, doc("用户偏好简短回答，不要寒暄。")),
    ("R2", False, "agent", M, doc("发布流程见 release 文档的第三节。")),
    # R3 体量超限（4000 字节）
    ("R3", True, "agent", M, doc("甲" * 1400)),
    ("R3", True, "agent", M, doc("乙" * 1500)),
    ("R3", True, "agent", M, doc("丙" * 1600)),
    ("R3", False, "agent", M, doc("结论：短。")),
    ("R3", False, "agent", M, doc("丁" * 100)),
    ("R3", False, "agent", M, doc("戊" * 500)),
    # R4 追加式更新
    ("R4", True, "agent", M, doc("## 更新 2026-02-01\n改为周五发布。以此为准。")),
    ("R4", True, "agent", M, doc("### 补充 2026-03-05\n新增一条例外。以此为准")),
    ("R4", True, "agent", M, doc("## 修订 2026-04-02\n上限改成 90 天，以此为准。")),
    ("R4", False, "agent", M, doc("## 发布节奏\n每周二发布。")),
    ("R4", False, "agent", M, doc("结论：每周二发布。")),
    ("R4", False, "agent", M, doc("## 更新说明\n本节只记录当前结论。")),
    # R5 占位纸条（正文 < 80 字）
    ("R5", True, "agent", M, doc("已迁移至 knowledge/release.md。")),
    ("R5", True, "agent", M, doc("内容已移走，见 knowledge/git-style.md。")),
    ("R5", True, "agent", M, doc("搬至 archive/old-release.md 保存。")),
    ("R5", False, "agent", M, doc(LONG + "已迁移至 knowledge/release.md。")),
    ("R5", False, "agent", M, doc("发布前运行测试，失败则不发布。")),
    ("R5", False, "agent", M, doc("这是一条普通偏好：回答先给结论。")),
    # R6 核对日期格式
    ("R6", True, "agent", M, doc(verified_at="2026/01/10")),
    ("R6", True, "agent", M, doc(verified_at="2026.1.10")),
    ("R6", True, "agent", M, doc(verified_at="26-01-10")),
    ("R6", False, "agent", M, doc(verified_at="2026-01-10")),
    ("R6", False, "agent", M, doc(verified_at="2025-12-31")),
    ("R6", False, "agent", M, doc(verified_at="2026-03-05")),
    # R7 实时数字副本（kind 非 pointer）
    ("R7", True, "agent", M, doc("今日转化率 3.2%，较昨日上升。")),
    ("R7", True, "agent", M, doc("当前库存 120 个，需要补货。")),
    ("R7", True, "agent", M, doc("截至今天已有 35 个用户注册。")),
    ("R7", False, "agent", M, doc("今日转化率 3.2%，较昨日上升。", kind="pointer", ttl_days=90)),
    ("R7", False, "agent", M, doc("当前版本 v2，用于测试。")),
    ("R7", False, "agent", M, doc("实时数据请到 BI 系统查询，本文只记查法。")),
    # R8 必填字段与取值
    ("R8", True, "agent", M, doc(ttl_days=None)),
    ("R8", True, "agent", M, doc(ttl_days=60)),
    ("R8", True, "agent", M, doc(scope="team")),
    ("R8", False, "agent", M, doc()),
    ("R8", False, "agent", M, doc(scope="project:shop", kind="fact", ttl_days=30)),
    ("R8", False, "agent", M, doc(kind="policy", ttl_days=90)),
]
