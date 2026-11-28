# Investment Demo

Небольшое Flask-приложение с инвестиционными тарифами, профилем пользователя,
KYC и чатом поддержки. Репозиторий содержит демонстрационный код интерфейса и
серверной части.

> **DEMO / ВАЖНО:** платежи в этом проекте не подтверждаются и не являются
> доказательством перевода денег. Код не готов для использования с реальными
> деньгами или в production без отдельного аудита, платёжного провайдера,
> контроля балансов, защиты от повторных операций и юридической проверки.

## Архитектура

- `app.py` — основной Flask entry point: сессии, auth routes, user/admin API и
  chat API. `server.py` оставлен как совместимый запускной модуль.
- `investments.py` — расчёт срока и дневного начисления `InvestmentDeposit`.
  Тарифы находятся в `InvestmentDeposit.PLAN_CONFIGS`.
- `database.py` — слой PostgreSQL/Neon через `psycopg`; при отсутствии
  `DATABASE_URL` инициализация БД откладывается, но операции, которым нужна БД,
  работать не будут.
- `templates/` и `bot_widget.html` — HTML-шаблоны и виджет интерфейса.
- `bot_worker.py` — интеграция с Telegram-ботом (если настроены переменные).

## Запуск

Требуется Python 3.10+ (рекомендуется виртуальное окружение):

```bash
python -m venv .venv
# Windows PowerShell
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python app.py
```

Приложение слушает `http://127.0.0.1:5000` (порт можно изменить через `PORT`).
Для production запускайте WSGI-сервером, например `gunicorn app:app`, и
задайте отдельный сильный секрет сессии.

## Переменные окружения

Секреты не должны попадать в Git. Локально используйте `.env`, который уже
игнорируется:

- `DATABASE_URL` — строка подключения PostgreSQL/Neon. Без неё операции БД
  недоступны.
- `FLASK_SECRET_KEY` — секрет Flask-сессий; обязателен при `APP_ENV=production`.
- `APP_ENV` или `FLASK_ENV` — при значении `production` включается secure cookie
  и проверка `FLASK_SECRET_KEY`.
- `PORT` — порт Flask (по умолчанию `5000`).
- `ADMIN_EMAIL` — email администратора (по умолчанию задан в demo-конфигурации;
  в реальном deployment задайте свой).
- `TELEGRAM_BOT_TOKEN`, `ADMIN_CHAT_ID` — опциональные параметры уведомлений
  поддержки в Telegram.

Не коммитьте `.env`, токены, пароли или реальные данные пользователей.

## Тесты и проверки

Тесты автономны: `tests/test_investments.py` не использует БД, а
`tests/test_app_security.py` проверяет Flask `test_client` и не подключается к
Neon. Запуск:

```bash
python -m pytest
python -m compileall -q .
```

Если зависимости ещё не установлены, сначала выполните `pip install -r
requirements.txt`.
