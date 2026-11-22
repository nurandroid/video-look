#!/usr/bin/env bash
# Деплой video-look на чистой Ubuntu 22.04/24.04 одной командой: sudo bash deploy.sh
# Повторный запуск безопасен: Docker и .env не трогаются, seed не дублирует данные.
set -euo pipefail

die() {
  echo "Ошибка: $*" >&2
  exit 1
}

# Значение переменной из .env (без кавычек: deploy.sh пишет только буквы и цифры).
env_value() {
  sed -n "s/^$1=//p" .env | tail -n 1
}

# Случайная строка из букв и цифр: её не нужно экранировать в .env и compose.
random_string() {
  local s
  s=$(head -c 1024 /dev/urandom | LC_ALL=C tr -dc 'A-Za-z0-9')
  printf '%s' "${s:0:$1}"
}

# Официальная инструкция: https://docs.docker.com/engine/install/ubuntu/
install_docker() {
  echo "==> Устанавливаю Docker из официального репозитория"
  export DEBIAN_FRONTEND=noninteractive
  apt-get update
  apt-get install -y ca-certificates curl
  install -m 0755 -d /etc/apt/keyrings
  curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
  chmod a+r /etc/apt/keyrings/docker.asc
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc]" \
    "https://download.docker.com/linux/ubuntu $VERSION_CODENAME stable" \
    > /etc/apt/sources.list.d/docker.list
  apt-get update
  apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin \
    docker-compose-plugin
  systemctl enable --now docker
}

[[ $EUID -eq 0 ]] || die "нужны права root, запустите: sudo bash deploy.sh"
[[ -f docker-compose.yml ]] || die "запустите из корня проекта (там, где docker-compose.yml)"
[[ -r /etc/os-release ]] || die "не найден /etc/os-release, поддерживается только Ubuntu"
# shellcheck source=/dev/null
. /etc/os-release
if [[ ${ID:-} != ubuntu || -z ${VERSION_CODENAME:-} ]]; then
  echo "Внимание: скрипт рассчитан на Ubuntu 22.04/24.04, а это ${PRETTY_NAME:-неизвестная ОС}." >&2
  exit 1
fi

if command -v docker >/dev/null && docker compose version >/dev/null 2>&1; then
  echo "==> Docker уже установлен: $(docker --version)"
  docker info >/dev/null 2>&1 || systemctl enable --now docker
else
  install_docker
fi
command -v curl >/dev/null || die "нужен curl: apt-get install -y curl"

if [[ -f .env ]]; then
  # Пароль БД уже записан в томе: новый сломал бы вход.
  echo "==> .env уже есть, значения не меняю"
  chmod 600 .env
  # Копия .env.example дала бы серверу известный JWT_SECRET (обход входа) и пароли.
  if grep -qE '^[^#]*(replace-with|change-me)' .env; then
    die "в .env остались заглушки из .env.example (replace-with…, change-me…).
Удалите .env — deploy.sh создаст новый со случайными секретами.
Если база уже создана со старым .env, сначала выполните: docker compose down -v (данные удалятся)."
  fi
else
  echo "==> Создаю .env со случайными секретами"
  (
    umask 077
    cat > .env <<EOF
JWT_SECRET=$(random_string 64)
POSTGRES_PASSWORD=$(random_string 32)
MINIO_ROOT_USER=$(random_string 16)
MINIO_ROOT_PASSWORD=$(random_string 32)
ADMIN_PASSWORD=$(random_string 16)
DEMO_PASSWORD=$(random_string 16)
COOKIE_SECURE=false
APP_PORT=80
EOF
  )
  chmod 600 .env
fi
jwt_secret=$(env_value JWT_SECRET)
[[ ${#jwt_secret} -ge 32 ]] || die "в .env JWT_SECRET пуст или короче 32 символов"
[[ -n $(env_value ADMIN_PASSWORD) && -n $(env_value DEMO_PASSWORD) ]] ||
  die "в .env не заданы ADMIN_PASSWORD и DEMO_PASSWORD"

APP_PORT=$(env_value APP_PORT)
APP_PORT=${APP_PORT:-8000}

echo "==> Собираю и запускаю сервисы (первый раз — несколько минут)"
docker compose up -d --build

echo "==> Жду готовности приложения"
for i in $(seq 90); do
  curl -fs --max-time 5 -o /dev/null "http://127.0.0.1:$APP_PORT/health" && break
  if [[ $i -eq 90 ]]; then
    docker compose logs --tail=50
    die "приложение не ответило на /health за 3 минуты (логи выше)"
  fi
  sleep 2
done

echo "==> Загружаю демо-данные"
docker compose exec -T app python -m app.seed

IP=$(hostname -I | awk '{print $1}')
cat <<EOF

Готово! Сайт: http://${IP:-localhost}:$APP_PORT/
Демо-видео обрабатываются, будут готовы через 1–2 минуты.

Логины (пароли также лежат в $(pwd)/.env):
  admin                              пароль $(env_value ADMIN_PASSWORD)
  moderator, anna, boris, vera       пароль $(env_value DEMO_PASSWORD)
Приватное видео anna открыто для boris и закрыто для vera.
EOF
