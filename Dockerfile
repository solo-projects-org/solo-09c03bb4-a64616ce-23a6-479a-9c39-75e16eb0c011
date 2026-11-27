FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

# 批次数据库目录(挂载卷持久化, 重启后仍可查询)
RUN mkdir -p /data && chown nobody:nogroup /data
ENV CTD_DB_PATH=/data/ctd.db

USER nobody
EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
