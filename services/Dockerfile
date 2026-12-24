# 저장소 맨 위에서 빌드한다: docker build -f services/Dockerfile .
FROM node:22-slim AS web
WORKDIR /web
COPY web/package.json web/package-lock.json ./
RUN npm ci
COPY web .
RUN npm run build

# api·realtime·워커·시뮬레이터가 같은 이미지를 쓰고, compose의 command만 다르다.
FROM python:3.12-slim
WORKDIR /app
COPY services/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY services .
COPY --from=web /web/dist admin
