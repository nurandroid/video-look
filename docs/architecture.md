# Архитектура video-look (MVP)

## Компоненты

```
Браузер ──HTTP──> app (FastAPI) ──> db (PostgreSQL)
                    │  └──────────> minio (S3-хранилище, наружу не открыто)
                    │
worker (тот же образ) ──> db (очередь = статус видео), minio, ffmpeg
```

- **app** — единственная точка входа: `/api`, `/docs`, статика из `frontend/`. Проверяет права на каждый запрос.
- **db** — PostgreSQL: все данные, кроме файлов.
- **minio** — S3-совместимое хранилище видео и превью. Наружу порт не публикуется. В compose используется образ `rustfs/rustfs` (совместимый с S3 заменитель MinIO: официальные образы MinIO больше не публикуются). Приложение общается по S3 API и не зависит от конкретной реализации.
- **worker** — фоновый процесс: раз в несколько секунд берёт видео со статусом `uploaded` (`SELECT ... FOR UPDATE SKIP LOCKED`), проверяет `ffprobe`, перекодирует в MP4 и делает превью, ставит `ready` или `failed`. Отдельной очереди нет.

## Решения

- **Загрузка и раздача идут через API**, без presigned-ссылок: один адрес и порт, права проверяются на каждый запрос (приватные видео), перемотка через HTTP Range.
- **Лимит размера** файла проверяется в API (`MAX_UPLOAD_MB`). Файл потоково пишется в S3.
- **Формат**: один MP4 (H.264 + AAC, `+faststart`) и JPEG-превью. Без HLS.
- **Проверка входа**: перед ffmpeg worker вызывает `ffprobe`; не-видео получает статус `failed`.
- **Миграции**: `alembic upgrade head` выполняется при старте контейнера `app`.
- **Слои**: api → services → db. Роутеры без бизнес-логики.

## Черновик таблиц БД

Создаются миграциями в задачах, где нужны.

| Таблица | Поля (основное) | Примечание |
|---|---|---|
| users | id, username (уник. без учёта регистра), password_hash, role (user/moderator/admin), created_at | пароль — argon2 |
| videos | id, owner_id → users, title, description, visibility (public/private), status (uploaded/processing/ready/failed/hidden), storage_key, thumbnail_key, duration_s, created_at | `hidden` ставит модератор |
| video_access | video_id → videos, user_id → users, PK (video_id, user_id) | кому владелец разрешил приватное видео |
| likes | user_id → users, video_id → videos, PK (user_id, video_id) | один лайк на пару |
| comments | id, video_id → videos, user_id → users, text, created_at | без ответов |
| subscriptions | subscriber_id → users, channel_id → users, PK (subscriber_id, channel_id) | канал = пользователь |
| reports | id, video_id → videos, reporter_id → users, reason, status (open/resolved), created_at | жалобы для модерации |

Индексы: `videos(owner_id)`, `videos(created_at)`, поиск по названию — `ILIKE` по `videos.title`, `comments(video_id)`. Плейлисты не включены (необязательная задача в конце).

## Безопасность (основное)

Пароли — argon2; сессия — JWT в httpOnly-cookie; роли проверяются на сервере; секреты только в окружении; MinIO и БД не опубликованы наружу; ограничение размера и проверка формата загружаемых файлов.
