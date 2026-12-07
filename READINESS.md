# Этап 1: локальная настройка и границы проверки

Состояние на 18 ноября 2026: Python 3.12.15 и Codex CLI 0.169.0-alpha.11.1 проверены локально. Системный `/usr/bin/python3` — 3.9.6; он не поддерживается для запуска. Поддерживаемая ветка приложения — Python 3.11–3.14, выбран 3.12. `codex login status` сообщил вход через ChatGPT. Проверка наличия флагов, features и разбор **точной команды анализа с `--help`** не обращаются к модели и не доказывают наличие квоты или работоспособность анализа.

Ключей Telegram/treg/Яндекс и Google OAuth нет. Исследование и бот не запускались. Пилотный бюджет не согласован. Ни один fixture не является результатом реального провайдера.

## Безопасное начало

Из каталога проекта:

```sh
/opt/homebrew/bin/python3.12 setup_env.py
.venv/bin/python readiness.py doctor
.venv/bin/python readiness.py doctor --require-ready
.venv/bin/python readiness.py estimate
.venv/bin/python readiness.py google-probe
.venv/bin/python -m unittest discover -s tests -v
```

На другом Mac сначала установите Python 3.12 и укажите фактический путь к нему. Setup не скачивает пакеты, не авторизует аккаунты и не включает автозапуск. Он создает `.venv`, пустую `.env` с правами 600 и `data` с правами 700. Повторный запуск сохраняет существующие настройки; небезопасные права не исправляются молча. Ядру нужна только стандартная библиотека. `requirements-auth.txt` нужен отдельно для ручного OAuth; этот пакет не установлен и его интеграция здесь не проверена.

**Не выполняйте `source .env`.** Конфигурацию читает Python как данные: известные имена, простые значения/кавычки, без подстановок, shell-команд, дубликатов и неизвестных ключей. Явные переменные окружения процесса имеют приоритет над `.env`. Пути `GOOGLE_TOKEN_FILE` и `REA_DB_FILE` относительно каталога проекта; абсолютные пути разрешены. Файлы секретов должны принадлежать пользователю и не иметь доступа группы/других; файл и пользовательские symlink в родительских каталогах запрещены. Системные root-owned алиасы macOS `/var` и `/tmp` допустимы. Не передавайте секреты в аргументах CLI и не вставляйте их в чат.

Doctor не делает HTTP-запросов к сервисам, не открывает базу и не создает документы. Он сообщает состояния `missing`, `configured_unverified`, `compatible_locally`, `blocked`; значения секретов и сырой вывод Codex не выводятся. `--require-ready` возвращает exit 2 при неполной конфигурации. `configuration_ready` не означает `live_verified` или `production_ready`. `bot.py doctor` — удобный эквивалент JSON-диагностики.

## Точные внешние предпосылки

| Сервис | Нужно от владельца | Что еще не доказано |
| --- | --- | --- |
| Telegram | Создать бота через BotFather, сохранить токен в `.env`, числовой `TELEGRAM_OWNER_ID`, отправить `/start` в личном чате | Настоящий getMe, доставка владельцу, long polling. Диагностический probe не читает и не поглощает getUpdates |
| treg | Аккаунт/организация, подходящий org-scoped токен, доступ к методам и баланс после согласования расходов; при необходимости `TREG_ORG` | Авторизация, реальное получение данных, фактическая цена и договорные ограничения. Метаданные каталога не проверяют аккаунт |
| Codex | Совместимый CLI, действующий вход, выбранный `CODEX_MODEL`, проверенные условия оплаты и квота | Реальный structured-output анализ, модель и расход; локальный вход через ChatGPT обнаружен, API key не предполагается |
| Google | Cloud project, включенные Docs API + Drive API, OAuth Desktop app, consent screen/test user, JSON клиента с правами 600, ручное OAuth-согласие под аккаунтом владельца | Обновление токена, запись Docs, загрузка внешнего изображения, политика публичного доступа; в Testing может истекать refresh token |
| Яндекс (необязательно) | Каталог, сервисный аккаунт/роль Search API, API key и `YANDEX_FOLDER_ID` вместе, биллинг, регион и проверенный тариф | Прямой вызов выдачи платный; бесплатной проверки ключа через поиск нет. Отсутствие ключа отражается как пробел |
| Приемка | Один выбранный владельцем домен, утвержденный бюджет и ручная фактологическая/визуальная проверка | Пилот намеренно отложен. Диагностический документ не заменяет приемку |

OAuth выполняет владелец вручную после локальной установки optional dependency:

```sh
.venv/bin/python -m pip install -r requirements-auth.txt
chmod 600 /absolute/path/client_secret.json
.venv/bin/python bot.py auth-google --client-file /absolute/path/client_secret.json
```

Права `drive.file` достаточны для созданных приложением документов. Администратор Workspace может запрещать anyone-sharing. Подключение Яндекс не открывает статистику чужой Метрики/Директа. Социальные/картографические/видеоканалы и история могут быть неполными: их релевантность/адаптеры относятся к следующим этапам.

## Бюджет: никакого согласия по умолчанию

Старое `0.75` удалено из шаблона. Одного `TREG_BUDGET_USD` недостаточно. До платного исследования владелец должен отдельно записать в приватную `.env`:

- `REA_PILOT_BUDGET_APPROVED=yes`, собственный `REA_PILOT_APPROVAL_ID` (ASCII буквы, цифры, `_`/`-`, до 64 символов), `REA_COST_REVIEWED=yes`;
- `REA_PILOT_BUDGET_USD` — общий согласованный бюджет пилота;
- `TREG_BUDGET_USD` — часть бюджета на treg; `REA_CODEX_ALLOWANCE_USD` — положительный резерв на анализ; `REA_YANDEX_ALLOWANCE_USD` — резерв на прямые запросы (ноль, если Яндекс отключен).

Для v2 также обязательны `REA_CODEX_POLICY_ID`, `REA_CODEX_CALL_RESERVE_USD`, `REA_CODEX_MAX_CALLS` и `REA_CODEX_UNKNOWN_ACTUAL_ACK=reserve_is_not_price` после проверки условий оплаты: [ADAPTIVE.md](ADAPTIVE.md). Шаблон оставляет их пустыми.

Сумма распределений не должна превышать общий бюджет. Денежные значения — USD до шести десятичных знаков; NaN/Infinity, отрицательные суммы и скрытое округление запрещены. Эти поля намеренно не заполнены. Gate проверяется в CLI, `Research.collect`, перед запуском анализа Codex и на фактической HTTP-границе treg/Яндекс. Вызов treg без положительного заголовка лимита или с лимитом выше согласованного отвергается до сети.

`estimate` оценивает максимальное число запросов **старого фиксированного сборщика**: 5 поисков + до 13 извлечений + 3 DataForSEO + до 3 Яндекс + 1 анализ Codex. Сумма предусмотренных потолков запросов treg — $0.740000; это **не предложение бюджета и не гарантия верхней границы списания**. Codex/Яндекс и собственные ключи оплачиваются отдельно. Для адаптивного v2 действуют отдельные проверяемые лимиты и обязательная per-call политика: [ADAPTIVE.md](ADAPTIVE.md); этот legacy estimate не оценивает v2. Worker этапа 2 использует общий durable ledger одной БД: атомарные резервы, сохраненный approval ID, ответы, сверки и неизвестные исходы. Старые прямые вызовы без `PaidSession` сохраняют только gate этапа 1. Контракты и ограничения — [DURABILITY.md](DURABILITY.md); распределение бюджета не выдается за доказанное списание.

## Проверенные публичные методы и стоимость

[Реальный снимок публичного каталога](diagnostics/provider-catalog-2026-11-18.json) содержит дату, методы, параметры и тарифные метаданные; это не платные ответы провайдера. Каждый рабочий метод — POST. Обновить сведения без ключей и `/call`:

```sh
.venv/bin/python readiness.py catalog --live
```

| Метод treg | Вход/назначение | Цена из каталога на дату проверки, не гарантия |
| --- | --- | --- |
| `treg.web.search` | `q`, опционально `limit`, `contents`; текущие публичные результаты | Routing с переменной ценой; значение `cost.value=0` не означает бесплатно |
| `treg.web.extract` | `url`; извлечение публичной страницы | Routing с переменной ценой; доступность зависит от сайта/провайдера |
| `dataforseo.google.domain.ranked_keywords` | domain, `location_code`, `language_code`, `limit`, фильтры; оценки Google | $0.012 + $0.00012 за keyword; 15 строк примерно $0.0138 |
| `dataforseo.web.backlinks.list` | один task в массиве, domain, `limit`, `mode`; внешние ссылки | $0.024 + $0.000036 за строку; 25 строк примерно $0.0249 |
| `dataforseo.x.dataforseo-labs-google-historical-rank-overview-live` | domain, location/language, `date_from`/`date_to`; месячные оценки | Переменная цена по месячным строкам; опубликованный ориентир $0.15, финальная цена может быть выше оценки |

Старый путь backlinks `dataforseo/backlinks/backlinks/live` вернул 404 в каталоге и заменен на `dataforseo.web.backlinks.list`. Worker v2 использует новый адаптер `location_code` с проверенным официальным каталогом пар страна/язык; неподдерживаемые регионы RU/BY и неизвестные пары запрещены. Старый `session=None` адаптер с `location_name` сохранён только для совместимости и не используется worker. Вызов на деньги для выяснения этого не выполнялся.

В ответе treg сохраняются `X-Treg-Call-Id`, подтвержденный `X-Treg-Cost-Micro` и неопределенные резервы. Отсутствующий/невалидный заголовок цены резервирует cap и не превращается в нулевое списание. Крупное списание выше cap отмечается `over_cap` и останавливает новые платные вызовы пилота. `X-Treg-Route-Max-Cost` может проверять только предварительную оценку; требуется запас и ограничение размера запроса. После неоднозначного сбоя резерв удерживается; повтор с новым ключом запрещен. Этап 2 сохраняет полные ответы и HTTP-байты до JSON-разбора; этап 4 добавляет allowlist и ограничения параметров/ответов: [ADAPTIVE.md](ADAPTIVE.md). Исторический и непроверенные маршруты запрещены; фактические тарифы аккаунта остаются live-предпосылкой. Codex/Яндекс без фактического USD usage удерживают резервы. Необязательный `REA_YANDEX_REQUEST_RESERVE_USD` задает проверенную оценку отдельного запроса; без него запрос удерживает всю долю Яндекса.

Официальные ссылки: [treg integration](https://treg.to/integrate.md), [ranked-keywords catalog](https://treg.to/catalog/endpoints/dataforseo.google.domain.ranked_keywords), [backlinks catalog](https://treg.to/catalog/endpoints/dataforseo.web.backlinks.list), [historical-rank catalog](https://treg.to/catalog/endpoints/dataforseo.x.dataforseo-labs-google-historical-rank-overview-live), [Яндекс schema](https://aistudio.yandex.ru/en/docs/search-api/api-ref/WebSearch/search), [Яндекс pricing](https://yandex.cloud/en/docs/search-api/pricing), [Codex pricing](https://developers.openai.com/codex/pricing). Последние две страницы не заменяют условия конкретного аккаунта/договора, текущий валютный курс и налоги; универсальный точный тариф в конфигурацию не зашит.

## Отдельные явные probes после настройки

```sh
.venv/bin/python readiness.py probe telegram --live
.venv/bin/python readiness.py probe google --live
.venv/bin/python readiness.py google-probe --live
.venv/bin/python readiness.py google-probe --live --share-link
```

Первые два: только `getMe`, либо refresh Google OAuth + чтение Drive about без персональных данных. Они не отправляют сообщения, не включают бота и не делают платное исследование. До `--live` сетевых операций нет.

Google probe при явном `--live` создает один явно диагностический приватный документ, записывает заголовок, ссылку, нативную таблицу 2×2 и публичный логотип Google. Структура и содержимое повторно читаются через Docs API; индексы ячеек берутся из ответа сервера, изменения применяются с конца. Работа с tabs поддерживается. Локальный приватный `data/google-probe.json` хранит ключ/ID для повторного запуска. При неполной/чужой структуре probe останавливается. Только дополнительный `--share-link` после полной read-back проверки создает `type=anyone, role=reader, allowFileDiscovery=false` и перечитывает permissions. Это проверка API, не доказательство анонимного открытия браузером; затем владелец проверяет ссылку в приватном окне и внешний вид. После проверки удалите диагностический документ и локальный state вручную. Сетевой probe в этом этапе не запускался.

Для изображений Docs API требует публичный URI; временное размещение реальных screenshot/chart assets, их удаление, подписи и визуальная проверка отчета относятся к этапу 6. Логотип probe не выдается за screenshot или график исследуемой компании. Основа: [Google tables](https://developers.google.com/workspace/docs/api/how-tos/tables), [Google images](https://developers.google.com/workspace/docs/api/how-tos/images), [Drive permissions.create](https://developers.google.com/workspace/drive/api/reference/rest/v3/permissions/create), [Desktop OAuth](https://developers.google.com/identity/protocols/oauth2/native-app).
