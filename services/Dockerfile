# api·realtime·워커·시뮬레이터가 같은 이미지를 쓰고, compose의 command만 다르다.
FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
