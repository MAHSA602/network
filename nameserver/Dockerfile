FROM python:3.12-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONPATH=/app
COPY nameserver ./nameserver
EXPOSE 53/udp
CMD ["python", "-m", "nameserver.server"]
