"""应用配置：基于 pydantic-settings 从 .env 读取。"""
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # LLM（火山方舟 Doubao-Seed-Evolving，兼容 OpenAI 接口）
    llm_api_key: str = ""
    llm_base_url: str = "https://ark.cn-beijing.volces.com/api/v3"
    llm_model: str = "doubao-seed-evolving"

    # 前缀缓存（显式缓存）：把 SYSTEM_PROMPT + 6 个工具定义存成服务端前缀，
    # 后续每轮用 previous_response_id 引用，不再重复传这段固定内容。
    #
    # 三个前提，缺一个就会创建失败：
    # 1. 只能走 Responses API——方舟的显式缓存不支持 Chat API；
    # 2. 要在方舟控制台「开通管理」里开通该模型的「推理（缓存）定价」能力；
    # 3. 前缀 input 需 ≥ 256 tokens（当前 SYSTEM_PROMPT + TOOLS 约 1.5k，够）。
    # 创建失败不会阻断主流程：自动回落到 Chat API，行为与关闭时完全一致。
    llm_prefix_cache: bool = False
    # 前缀缓存在服务端的保留时长（秒）。过期后下一轮请求会失败并触发重建，
    # 所以给足 1 天：这段前缀只有 1.5k token，一天的存储费不足 0.000001 元，
    # 而「过期导致的首次请求失败」对使用者是可感知的
    llm_prefix_cache_ttl: int = 86400

    # MySQL 运行时只读账号
    db_host: str = "127.0.0.1"
    db_port: int = 3306
    db_user: str = "nl2sql_readonly"
    db_password: str = "nl2sql_readonly_pwd"
    db_name: str = "nl2sql_shop"

    # 初始化用管理员账号（仅 init_db 脚本使用）
    db_admin_user: str = "root"
    db_admin_password: str = ""

    # 运行参数
    max_result_rows: int = 1000
    execute_timeout: int = 10
    max_repair_attempts: int = 2
    # 工具原子化后，一条多表问题的正常步数变长了：
    # list_tables + N 次 describe_table + 写 SQL 执行 + 结论。
    # 8 步在三表问题上会顶到上限（截断后 answer 变成「请换个问法」），
    # 12 留出一次 repair 或一次补充检索的余量
    max_agent_steps: int = 12
    # 一次 run 里 execute_sql 最多执行几次。这是个「止损阀」，不是步数上限：
    # 步数上限管的是所有工具，这里单独管真正落库的查询。实测一条「按月汇总」
    # 被模型跑了 6 遍（每遍一轮 LLM 往返 + 一次全量上下文重发），token 直接
    # 三倍。正常复杂题 2~3 次（首次 + 修正 + 复核）足够，4 留一次余量；
    # 达上限后不再执行，改为要求模型基于已有结果给结论，不会静默截断
    max_execute_calls: int = 4

    # 显式计划（S2）：off 不启用 / auto 仅复杂问题规划 / always 全部规划。
    # 默认 off 是刻意的——计划路径多一次 LLM 调用，收益必须先用
    # `scripts/evaluate.py --mode P` 量化，不能靠「看起来更像 agent」上线
    planner_mode: str = "off"
    # 计划最多几步（只含检索步骤，不含 query_sql）。检索场景 6 步已经能覆盖
    # 「4 张表 + 1 个指标 + 1 次取值确认」，再多基本是重复步骤
    planner_max_steps: int = 6

    # 计划里最多几个「探路查询」步骤（S4）。只允许 SELECT，结果压成事实注入上下文，
    # 不用来算最终答案——最终答案必须是一条可展示、可复核的 SQL。
    # 定为 2：一次确认量级/时间范围，一次确认取值分布；再多基本是在用 SQL 试错，
    # 而试错的成本（每次一次真实查询 + 一段上下文）比直接看结构高
    planner_max_queries: int = 2

    # 探路查询结果注入上下文时保留的预览行数。中间结果常见形态是「候选 TOP N」，
    # 5 行足够模型判断下一步；全量塞进 prompt 只会挤掉 DDL
    subquery_preview_rows: int = 5

    # 失败后重规划的次数上限（S3）。只有「信息类」失败会触发（表/列不存在、
    # 结果为空、口径越界），每次多一次 high 档 LLM 调用。
    # 定为 1 而不是 2：第一次补检索若没救回来，说明缺的不是信息（可能是问题本身
    # 无解），再补一轮只是把同样的钱花第二次
    max_replans: int = 1

    # 语义解析（QuerySpec）：关掉后行为回到纯文本链路，用于回滚与 A/B
    semantic_parse: bool = True
    # 词典完全没命中时，是否额外问一次模型补解析。输出必须过白名单，
    # 所以最坏情况是「多花一次调用、结果被丢弃」，不会污染链路
    semantic_llm_fallback: bool = True
    # 相对时间（上月/本月/近 7 天）的锚点：data=数据里的最后一天，today=当天。
    # 演示库截止 2011-12-09，锚当天的话「上月」永远是空集；接真实业务库改成 today
    semantic_time_anchor: str = "data"

    # 缓存（Redis 不可用时自动降级为无缓存）
    redis_url: str = "redis://127.0.0.1:6379/0"
    cache_ttl: int = 3600

    # 鉴权（AUTH_PASS 为空则关闭鉴权，方便本地开发）
    jwt_secret: str = ""
    jwt_expire_seconds: int = 86400  # 1 天
    auth_user: str = "admin"
    auth_pass: str = ""

    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )


settings = Settings()
