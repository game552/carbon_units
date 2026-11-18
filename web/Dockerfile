# syntax=docker/dockerfile:1.7
# Образ фронтенда: React + Vite собирается в builder-стадии, готовую статику
# отдаёт nginx. Контекст сборки — каталог web/ (см. docker-compose.yml).

FROM node:24-alpine AS build

WORKDIR /app

# Зависимости отдельным слоем: слой переиспользуется, пока не менялся lock-файл.
COPY package.json package-lock.json ./
RUN npm ci --no-audit --no-fund

# Исходники и сборка: tsc --noEmit + vite build → /app/dist.
COPY . .
RUN npm run build

FROM nginx:alpine

# Конфиг сервера: SPA fallback и прокси /api на сервис api.
COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=build /app/dist /usr/share/nginx/html

EXPOSE 80

# Команда по умолчанию (nginx -g 'daemon off;') наследуется из базового образа.
