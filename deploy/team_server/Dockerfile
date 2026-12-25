FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY . /app

ENV PAODAN_TEAM_MODE=1 \
    PAODAN_HOST=0.0.0.0 \
    PAODAN_PORT=8765 \
    PAODAN_DB_PATH=/data/paodan_team.db

VOLUME ["/data"]
EXPOSE 8765

CMD ["python3", "-m", "app.dashboard.server", "--host", "0.0.0.0", "--port", "8765", "--db", "/data/paodan_team.db"]
