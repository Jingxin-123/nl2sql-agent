# 数据分析助手 Agent - 镜像
FROM python:3.11-slim

WORKDIR /app

# 安装依赖（先复制依赖文件以利用构建缓存）
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 拷贝项目代码与数据
COPY app ./app
COPY data ./data
COPY tests ./tests
COPY .env.example .env

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
