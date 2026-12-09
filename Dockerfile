# 备用检定台曲线库恢复台 —— 纯 Python 标准库，无需 pip 依赖
FROM python:3.12-slim

WORKDIR /app
COPY app/ /app/app/

# 数据卷：备份段、快照、恢复会话、审计日志全部落在这里
VOLUME ["/data"]

ENV RECOVERY_HOST=0.0.0.0 \
    RECOVERY_PORT=8080 \
    RECOVERY_DATA_DIR=/data \
    PYTHONUNBUFFERED=1

EXPOSE 8080

HEALTHCHECK --interval=10s --timeout=3s --retries=5 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/health').status==200 else 1)"

# 隔离模式运行：忽略数据卷中的 PYTHONPATH/植入模块，脚本目录自动在 sys.path[0]
CMD ["python", "-I", "/app/app/main.py"]
