FROM python:3.12-slim
RUN pip install -U pyTelegramBotAPI
WORKDIR /app
COPY host_bot.py .
ENV DATA_DIR=/data
CMD ["python", "host_bot.py"]
