FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 EXECUTOR_CONFIG=/etc/executor/config.yaml
WORKDIR /srv/executor
COPY pyproject.toml ./
COPY requirements.lock ./
COPY app ./app
RUN pip install --no-cache-dir -r requirements.lock && pip install --no-cache-dir --no-deps . && useradd --uid 10001 --create-home executor \
    && mkdir -p /data && chown executor:executor /data
USER 10001:10001
EXPOSE 8080
CMD ["ai-executor", "api"]
