FROM python:3.12-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONPATH=/app
COPY common ./common
COPY client ./client
COPY mailserver ./mailserver
COPY nameserver ./nameserver
COPY tests ./tests
CMD ["python", "-m", "client.cli", "--host", "mail-a"]
