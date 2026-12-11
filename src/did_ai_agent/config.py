"""运行配置。全部经 env 读入,默认值保证**离线可跑**(fake planner)。"""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="DID_AI_", env_file=".env", extra="ignore")

    planner: str = "fake"  # fake | langchain
    # model 用 "<provider>:<model-id>":deepseek 走 langchain-deepseek
    model: str = "deepseek:deepseek-flash"
    base_url: str = ""  # 留空 = 用 langchain-deepseek 的默认端点;本地桩测试才填
    api_key: str = ""  # 也从 DEEPSEEK_API_KEY 读(见下方 resolve_api_key)
    temperature: float = 0.0

    max_turns: int = 6
    rate_limit_per_min: int = 30
    audit_size: int = 200

    # 对外服务保护:service_api_key 为空则不鉴权(本地/内网默认);设置后走 X-API-Key
    service_api_key: str = ""
    max_request_bytes: int = 64 * 1024
    risk_rate_limit_per_min: int = 60
    risk_cache_ttl_seconds: float = 60.0
    risk_cache_size: int = 256

    # 会话生命周期:过期后 /resume 返回 410;容量按 LRU 淘汰
    session_ttl_seconds: int = 1800
    session_max_count: int = 1000

    # 上下文边界:0 = 只看本轮;N = 最近 N 轮(轮以 turn_id 划分)
    context_turns: int = 0
    context_max_chars: int = 8000

    # 超时:单次模型调用 / 单轮总时长(含所有工具往返)
    model_timeout_seconds: float = 60.0
    turn_timeout_seconds: float = 90.0

    # checkpointer:sqlite(默认,重启不丢) | memory(测试用)
    checkpoint_backend: str = "sqlite"
    checkpoint_path: str = "data/checkpoints.sqlite"

    # B 线:交易风险分析的取证来源。现在只有 fixture;接 RPC 后加 rpc。
    risk_source: str = "fixture"  # fixture | rpc
    risk_fixtures: str = "fixtures/risk"
    # 启用的链(逗号分隔);链的 RPC/元数据默认值见 risk/chains.py
    risk_chains: str = "1"
    # 覆盖或新增链:{"56": {"rpc_url": "...", "metadata_url": "..."}}
    risk_chain_overrides: str = ""
    risk_http_timeout: float = 5.0
    # 4byte 目录:合约没有 ABI 时兜底解析函数名(不影响定级,失败就降级)
    risk_fourbyte: bool = True
    risk_fourbyte_url: str = "https://www.4byte.directory"

    # 地址情报(危险地址 + 标签);库不存在时服务照常起,但相关规则会降级为 unknown
    intel_enabled: bool = True
    intel_db: str = "data/intel/intel.sqlite"

    # GoPlus 恶意地址 API(官方免费)。默认关闭;打开后:
    # - 配了 app_key/secret:走签名换 token(配额以控制台为准)
    # - 没配:匿名调用(免 key,实测可用但限流更严,只适合验证/小流量)
    goplus_enabled: bool = False
    goplus_app_key: str = ""
    goplus_app_secret: str = ""
    goplus_ttl_seconds: int = 86400  # 查询结果缓存 24h
    goplus_max_checks: int = 3  # 单笔交易最多查几个地址,防配额被一笔交易吃光
    goplus_max_token_checks: int = 2  # 单笔交易最多查几个代币安全


@lru_cache
def get_settings() -> Settings:
    return Settings()


def resolve_api_key(settings: "Settings") -> str:
    """显式配置优先,其次读常见的 provider key 环境变量。"""
    import os

    return (
        settings.api_key
        or os.environ.get("DEEPSEEK_API_KEY", "")
        or os.environ.get("OPENAI_API_KEY", "")
    )
