"""LLM 用量成本估算辅助（纯本地估算，不联网、不依赖官方计费接口）。

价格表按「每百万 token 人民币」维护，可按需增删条目；
模型名匹配规则：去掉 provider 前缀后，优先精确匹配，其次取包含的关键字中最长者（更具体的规则优先）。
未匹配任何条目的模型按 0 计费，并在接口 note 中说明口径。
"""

# (匹配关键字, 输入 元/百万 token, 输出 元/百万 token)
# 关键字统一小写；新增模型时尽量让具体型号排在通用系列之前即可（匹配时会取最长关键字）。
PRICE_TABLE: tuple[tuple[str, float, float], ...] = (
    # DeepSeek
    ("deepseek-reasoner", 4.0, 16.0),
    ("deepseek-chat", 2.0, 8.0),
    ("deepseek-v3", 2.0, 8.0),
    ("deepseek-r1", 4.0, 16.0),
    # 智谱 GLM
    ("glm-4.7", 4.0, 16.0),
    ("glm-4.6", 4.0, 16.0),
    ("glm-4.5", 4.0, 16.0),
    ("glm-4-flash", 0.0, 0.0),
    ("glm-4-air", 0.5, 0.5),
    ("glm-4-plus", 5.0, 5.0),
    ("glm-4", 5.0, 5.0),
    ("glm-z1", 0.0, 0.0),
    # 通义千问 Qwen
    ("qwen-max", 2.4, 9.6),
    ("qwen-plus", 0.8, 2.0),
    ("qwen-turbo", 0.3, 0.6),
    ("qwen-long", 0.5, 2.0),
    ("qwen3", 1.0, 4.0),
    ("qwen2.5", 0.8, 2.0),
    # Moonshot / Kimi
    ("kimi-k2", 4.0, 16.0),
    ("moonshot-v1-128k", 60.0, 60.0),
    ("moonshot-v1-32k", 24.0, 24.0),
    ("moonshot-v1-8k", 12.0, 12.0),
    ("moonshot", 12.0, 12.0),
    # OpenAI（按约 7.2 汇率折人民币粗估）
    ("gpt-4o-mini", 1.1, 4.3),
    ("gpt-4o", 18.0, 72.0),
    ("gpt-4.1-mini", 2.9, 11.5),
    ("gpt-4.1", 14.4, 57.6),
    ("gpt-5-mini", 1.8, 14.4),
    ("gpt-5", 9.0, 72.0),
    ("o4-mini", 8.0, 32.0),
    ("o3-mini", 8.0, 32.0),
    ("o3", 14.4, 57.6),
    ("o1-mini", 8.0, 32.0),
    ("o1", 108.0, 432.0),
)

USAGE_COST_NOTE = (
    "estimated_cost 为本地估算（人民币）：按内置模型单价表以每百万 token 粗略计算，仅供参考，"
    "请以各模型官方账单为准；未匹配到价格表的模型按 0 计费。"
    "cache_hit_tokens 为 prompt_tokens 中被供应商命中缓存的子集（非额外 token），"
    "cache_hit_rate = 窗口内缓存命中输入 tokens / 输入 tokens × 100（供应商口径；"
    "旧数据无缓存字段按 0 计）。"
)


def match_price(model: str | None) -> tuple[float, float] | None:
    """按模型名模糊匹配 (输入单价, 输出单价) 元/百万 token；未知返回 None。"""
    name = (model or "").strip().lower()
    if not name:
        return None
    # 去掉 "openai/gpt-4o-mini"、"deepseek/deepseek-chat" 之类 provider 前缀
    if "/" in name:
        name = name.rsplit("/", 1)[-1].strip()
    if not name:
        return None

    exact = None
    best: tuple[str, float, float] | None = None
    for key, inp, out in PRICE_TABLE:
        if name == key:
            exact = (key, inp, out)
            break
        if key in name and (best is None or len(key) > len(best[0])):
            best = (key, inp, out)
    hit = exact or best
    if hit is None:
        return None
    return hit[1], hit[2]


def estimate_cost(model: str | None, prompt_tokens: int, completion_tokens: int) -> float:
    """估算单次/聚合用量成本（元）；未知模型返回 0.0。"""
    price = match_price(model)
    if price is None:
        return 0.0
    inp_price, out_price = price
    cost = (max(0, int(prompt_tokens)) * inp_price + max(0, int(completion_tokens)) * out_price) / 1_000_000
    return round(cost, 6)
