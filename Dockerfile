# uv 单独一层:版本固定,和 CI 用同一套工具链(升级时改这一行)
FROM ghcr.io/astral-sh/uv:0.13.12 AS uv

FROM python:3.13-slim

COPY --from=uv /uv /uvx /bin/

WORKDIR /app

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PYTHONUNBUFFERED=1 \
    DID_AI_CHECKPOINT_PATH=/app/data/checkpoints.sqlite \
    DID_AI_LOG_FILE=/app/logs/did-ai-agent.log

# 先装依赖:只拷清单,项目本身 --no-install-project,这样改代码不会让依赖层失效
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project

COPY src ./src
COPY knowledge ./knowledge
COPY fixtures ./fixtures
COPY scripts ./scripts
COPY tests/evals ./tests/evals
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN uv sync --frozen --no-dev

# 非 root 运行;data/logs 归 app 所有,命名卷会继承这个属主
RUN chmod +x /usr/local/bin/docker-entrypoint.sh \
    && useradd --create-home --uid 10001 app \
    && mkdir -p /app/data /app/data/intel /app/logs \
    && chown -R app:app /app
USER app

ENV PATH="/app/.venv/bin:$PATH"
EXPOSE 8099
VOLUME ["/app/data"]

HEALTHCHECK --interval=30s --timeout=3s --start-period=90s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8099/healthz', timeout=2)"

# 单 worker:会话表、在途互斥、幂等台账都在进程内,多 worker 会各记一份。
# 等这些状态迁到 Redis/Postgres 之后再谈扩容。
ENTRYPOINT ["docker-entrypoint.sh"]
CMD ["uvicorn", "did_ai_agent.app:app", "--host", "0.0.0.0", "--port", "8099"]
