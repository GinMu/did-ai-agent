FROM python:3.13-slim

# uv 的可执行文件(和 CI 用同一套工具链;固定版本可以换成 :0.x.y)
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

WORKDIR /app

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PYTHONUNBUFFERED=1

# 先装依赖:只拷清单,项目本身 --no-install-project,这样改代码不会让依赖层失效
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project

COPY src ./src
COPY knowledge ./knowledge
RUN uv sync --frozen --no-dev

ENV PATH="/app/.venv/bin:$PATH"
EXPOSE 8099

# 会话默认落在 SQLite:容器里挂一个卷到 /app/data 就能重启续跑
VOLUME ["/app/data"]

CMD ["uvicorn", "did_ai_agent.app:app", "--host", "0.0.0.0", "--port", "8099"]
