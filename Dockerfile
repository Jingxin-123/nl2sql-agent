# 数据分析助手 Agent - 镜像
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=Asia/Shanghai

WORKDIR /app

# 安装依赖（先复制依赖文件以利用构建缓存）
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 拷贝项目代码与数据
COPY app ./app
COPY data ./data
COPY scripts ./scripts
COPY tests ./tests

# 不把 .env 打进镜像：配置一律由环境变量注入（docker-compose / k8s）
# 本地 .env 只在裸机运行时使用

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=3s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=2)"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
