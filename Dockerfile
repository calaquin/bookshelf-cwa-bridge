FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY bridge.py /app/bridge.py
USER 1000:1000
EXPOSE 8795
CMD ["python", "-u", "/app/bridge.py"]
