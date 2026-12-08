FROM python:3.12-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends tzdata ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && install -d -m 0700 -o 10001 -g 10001 /var/lib/work-task-bot
WORKDIR /app
COPY bot.py test_bot.py ./
USER 10001:10001
RUN python -m unittest -q test_bot
CMD ["python", "bot.py"]
