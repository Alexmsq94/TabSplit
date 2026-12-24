FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY requirements.txt .
RUN python -m pip install --no-cache-dir -r requirements.txt
COPY tabsplit ./tabsplit
RUN mkdir -p /app/data && useradd --system --uid 10001 tabsplit && chown -R tabsplit:tabsplit /app
USER tabsplit
CMD ["python", "-m", "tabsplit.bot"]
