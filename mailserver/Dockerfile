FROM python:3.12-slim
# iproute2 -> tc (packet-loss experiment), tcpdump -> pcap capture inside the container
RUN apt-get update && apt-get install -y --no-install-recommends iproute2 tcpdump \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONPATH=/app
COPY common ./common
COPY mailserver ./mailserver
EXPOSE 2525
CMD ["python", "-m", "mailserver.server"]
