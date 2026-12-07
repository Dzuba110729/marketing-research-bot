# REA Growth: macOS operations

Исходники остаются в Documents. Рабочая копия запускается из
`~/Library/Application Support/REA Growth`, чтобы фоновые процессы не зависели от
разрешения TCC на чтение Documents. Исходная `.venv` не переносится: для каждого
release создаётся новая Python 3.12 venv из `requirements-runtime.lock` с SHA-256
и локального wheelhouse. Текущий binary lock предназначен для macOS arm64,
Python 3.12, macOS 14+. Для другой платформы нужен отдельно проверенный lock.

Подготовленный plist, установленный plist, загруженный service и работающий бот —
разные состояния. `status` показывает их отдельно. `login_launch_verified=false`
остаётся честным: факт автоматического запуска после настоящего нового входа
проверяет владелец. Успешные fake launchctl tests этого не подтверждают.

## Локальная настройка владельца

Можно открыть двойным щелчком **REA Growth.command**. Меню не выполняет `source
.env`, не включает бота автоматически и не требует передавать секреты в чат.
Эквивалентные команды ниже выполняются из папки исходников:

```sh
.venv/bin/python ops.py dry-run
.venv/bin/python ops.py stage
.venv/bin/python ops.py install
.venv/bin/python ops.py check
.venv/bin/python ops.py status
```

Wheelhouse этой машины подготовлен локально. На чистой копии сначала выполнить
`/opt/homebrew/bin/python3.12 setup_env.py`, затем скачать только зафиксированные
пакеты (это public package download, без аккаунтной авторизации):

```sh
.venv/bin/python -m pip download --only-binary=:all: --require-hashes -r requirements-runtime.lock -d data/wheelhouse
```

Matching Chrome for Testing в новом headless-режиме устанавливается официальным
Playwright installer (только public download, пользовательские профили не нужны):

```sh
PLAYWRIGHT_BROWSERS_PATH=data/browsers .venv/bin/python -m playwright install chromium --no-shell --no-remove
```

При необходимости восстановить зависимости исходной venv тем же lock:
`.venv/bin/python -m pip install --no-index --find-links data/wheelhouse --require-hashes -r requirements-runtime.lock`.
Не передавайте `--no-sandbox` Chromium; offline engine требует сохранённого sandbox.

`stage` создаёт release с абсолютными путями и переносит начальную SQLite через
backup API под process lock. Если в исходниках базы ещё нет, создаёт пустую
схему без бюджета/заданий. Начальные `.env`/OAuth копируются приватно;
`REA_DB_FILE` и `GOOGLE_TOKEN_FILE` внутри runtime фиксируются на
`data/jobs.sqlite3` и `data/google-token.json`. Внешние абсолютные файлы при
начальном переносе проверяются и копируются; путь к Documents не остаётся
рабочим storage. После staging именно runtime `.env` — рабочая конфигурация.
Не запускайте одновременно исходную копию и runtime: разные БД не разделяют
общий бюджет и Telegram offset. Staging не является разрешением повторять
оплаченные операции или менять approval ID.

`install` сохраняет private plist в `~/Library/LaunchAgents/ru.rea.growth-bot.plist`,
помечает его Disabled и вызывает `launchctl disable`; bootstrap не выполняет.
Секретов/бюджета в plist нет. Все ключи остаются в private runtime `.env`.
Вложенные каталоги состояния — 700, config/token/SQLite/logs/backups — 600.

До включения владелец локально завершает:

1. Создать Telegram bot, записать token и свой **private numeric ID**. Получение
   своего ID — пользовательская разовая процедура; `health`, `check` и
   `activate` не вызывают `getUpdates` и не отправляют сообщения.
2. Задать treg credentials и при необходимости опциональные Яндекс credentials.
   Фактический доступ и платные квоты не проверяются бесплатными probes.
3. Проверить текущие тарифы и заполнить ВСЕ поля согласия/распределения/резервов
   из [READINESS.md](READINESS.md), включая model-call policy. Ни staging,
   установка, обновление, restart, restore, ни recovery review бюджет не выдают.
4. Проверить совместимый Codex CLI и действующий вход. Login metadata не
   подтверждает качество модели, доступную квоту или стоимость inference.
   Фоновый PATH сохранён явно, shell startup files не читаются. Если путь к
   Codex изменился после обновления приложения, повторить stage/install.
5. Создать Google Desktop OAuth client, включить Drive/Docs APIs и проверить
   политику link sharing. Private client JSON (600) указать в меню или:

   ```sh
   .venv/bin/python ops.py auth-google --client-file /absolute/private/client.json
   ```

   OAuth открывает пользовательский браузер только при этой явной команде.
   Уже существующий refresh token не перезаписывается. Зависимости OAuth уже
   входят в runtime lock. Probe не создаёт Google документы.
6. Выполнить `check --live`, затем `activate --live`. Это свежие проверки exact
   staged interpreter/environment: конфигурация/бюджет/CLI, целостность БД,
   реальные offline Chromium pixels, Telegram getMe, Google refresh+Drive read,
   getWebhookInfo. Наличие webhook блокирует polling; автоматически не удаляем.
   Пустые ключи/неутверждённый бюджет блокируют запуск ДО сети/бота.
7. После активации проверить `status` и `health`. После нового реального входа
   в macOS повторить проверку: loaded/active, свежие supervisor И bot heartbeat,
   worker alive, last_poll_success, logs. Проверить actual background TCC/login
   поведение. При запрете фоновой активности в Login Items разрешение даёт
   владелец. Глобальные sleep/security/Full Disk Access настройки скрипт не меняет.
8. Выбрать конкурента и выполнить отдельно согласованный pilot из этапа 9.
   Активация начинает Telegram polling и может возобновить имеющиеся разрешённые
   задания; это не тест с выбранным разработчиком конкурентом.

Обычные diagnostics не делают сетевых/модельных/платных вызовов. `check --live`
делает только перечисленные identity/read-only probes; публикация, сообщения,
provider /call и model inference здесь не выполняются. Это проверка предпосылок,
не production acceptance и не обещание доступа ко всем источникам.

## Обновление и остановка

```sh
.venv/bin/python ops.py deactivate
.venv/bin/python ops.py backup --archive /absolute/private/NEW-backup-directory
.venv/bin/python ops.py stage
.venv/bin/python ops.py install
.venv/bin/python ops.py check
# Только после проверки владельцем нужной конфигурации:
.venv/bin/python ops.py activate --live
# Явный restart с повторной readiness-проверкой:
.venv/bin/python ops.py restart --live
# Удалить только LaunchAgent; данные/runtime остаются:
.venv/bin/python ops.py uninstall
```

Обновление отказывается работать при живом supervisor/DB lock. Оно создаёт
отдельный release, проверяет imports/dependencies/DB/browser paths и реальный
offline Chromium в новой venv,
затем атомарно меняет installation.json. Предыдущий release и previous-installation
остаются; private config, SQLite, токен, holds, approvals, receipts и checkpoints
не заменяются. Неудачный build сохраняется как incomplete и не становится текущим.
После изменения source code нужно stage/install; сам runtime не подтягивает
файлы из Documents. Автоматического downgrade схемы и удаления старых release нет.

LaunchAgent запускает supervisor с KeepAlive=false. Supervisor проверяет свежие
предпосылки перед каждым дочерним запуском. Missing credentials, budget, permanent
auth, recovery или browser failure сразу дают blocked. Явные временные сетевые
ошибки/429/5xx оставляют supervisor в waiting_network с heartbeat, без bot polling;
повторы через 5/15/60/180/300 секунд (затем не чаще 300 секунд; больший Retry-After
до часа учитывается), SIGTERM прерывает ожидание и текущий preflight.
Для неожиданного падения дочернего процесса: пять restart с задержками
5/15/60/180/300 секунд, затем stopped/restart_exhausted до явного restart.
Успешный exit и startup/config exits 2/78 не запускают повторов. Новый вход в
macOS заново запускает разрешённый LaunchAgent. Нет бесконечного failing
KeepAlive и нет автоматического сброса счётчика после «долгой работы».

deactivate сначала persistently disable, затем bootout и проверяет освобождение
supervisor/SQLite process locks. SIGTERM прекращает принятие новых updates/фаз,
даёт текущей ограниченной фазе завершить checkpoint и join worker/reporter.
При превышении shutdown deadline supervisor завершает сохранённое дерево своих
процессов, включая независимые screenshot sessions, и сверяет PID identity.
ExitTimeOut=260 секунд; kill остаётся последним способом остановки зависшего
процесса. Незавершённые paid intents на recovery становятся unknown с удержанием
резерва; они не повторяются автоматически. Нельзя гарантировать получение
remote receipt при kill/сбое питания. `status` не выдаёт ошибку доступа launchctl
за подтверждённое inactive состояние.

Сон/отсутствие сети могут останавливать полезную работу. После wake polling
использует существующие bounded API retries и durable checkpoints. Initial
preflight при временном отсутствии сети остаётся waiting_network и автоматически
повторяет только бесплатные readiness probes; bot запускается после readiness.
Permanent auth/config ошибки остаются blocked до исправления и явного restart. Работа с закрытой крышкой не обещана. Настройки сна не
меняются; `caffeinate` по умолчанию не используется.

## Health и закрытые журналы

`health` читает только local heartbeat и read-only SQLite aggregate counts.
Он не открывает Store recovery, не расходует Telegram updates, не проверяет
модель и не инициирует работу. Supervisor heartbeat раз в ≤5 секунд отражает
checking/waiting_network/running/backoff/stopping/stopped/blocked. Bot heartbeat отдельно
показывает worker_alive и last_poll_success. Свежесть ≤30 секунд означает
живость локального monitor, а не factual coverage, работу провайдера или прогресс.
Независимый pulse сохраняется и во время preflight; это отражает живость monitor,
а не успешность ещё не завершённой проверки.

`data/logs/operation.log` ротируется: ≤1 MB × (текущий + 3 архива), 600 внутри
700 каталога. Worker пишет тип ошибки вместо произвольного raw exception/evidence;
formatter скрывает известные credentials, URLs/token-подобные значения и переносы
строк, не пишет traceback. Child stdout/stderr направлены в /dev/null, чтобы
launchd не создавал неограниченный raw log. Очередь/полные evidence/receipts
остаются в private SQLite; не пересылайте БД или backup в публичные каналы.

## Backup и восстановление

Backup требует остановленного runtime. SQLite online backup API включает
committed WAL, затем проверяются integrity, foreign keys, schema v2, все
обязательные таблицы и SHA-256 каждого embedded artifact. ВСЕ checkpoints,
screenshots, DOCX, source/raw evidence, approvals, pilot, holds, calls, decisions,
progress/final/publication receipts, offset/cooldown и event journal находятся
в SQLite и обязательны. Не копируйте только jobs table или один DB-файл без WAL.

Новая private backup-папка содержит jobs.sqlite3, config.env, существующий OAuth
token и manifest с SHA/counts. Вывод backup не содержит секретов, но сам архив
содержит. Храните его в защищённом локальном/зашифрованном хранилище по своему
правилу retention. Скрипт ничего автоматически не удаляет. Browsers/wheelhouse,
venv, demo/source previews/renders и logs — восстанавливаемые caches, в обязательный
backup не входят. Required screenshots/rendered document находятся внутри DB.

Для восстановления на этой машине сначала отключить service и сделать backup
текущего состояния, если БД читается. Проверка архива идёт ДО замены файлов:

```sh
.venv/bin/python ops.py deactivate
.venv/bin/python ops.py restore --archive /absolute/private/backup-directory
# Если target DB уже существует, default откажет. Явный вариант сохраняет
# прежние DB/WAL/SHM в private quarantine, а не удаляет:
.venv/bin/python ops.py restore --archive /absolute/private/backup-directory --quarantine-existing
```

Текущие config/token всегда сохраняются; backup копии берутся только при их
отсутствии. Restore НИКОГДА не включает бота. До изменения файлов создаётся
recovery-required.json: interrupted restore также оставляет запуск заблокированным.
Утерянные из старого snapshot remote paid calls/создания/публикации/доставки могут
уже существовать. Одной целостности SQLite недостаточно для разрешения replay.
Нужны последние billing/publication/Telegram receipts, удалённая сверка outcomes
и консервативное восстановление ВСЕХ post-backup расходов/holds в journal по
[DURABILITY.md](DURABILITY.md); при неизвестном исходе retain exposure/pause.

После фактической ручной сверки владелец создаёт привязанный к текущей БД шаблон:

```sh
.venv/bin/python ops.py recovery-review --proof-file /absolute/private/owner-review.json
```

В private JSON локально заполнить proof_reference на реальные доказательства и
переключить три подтверждения на yes ТОЛЬКО после сверки. Затем:

```sh
.venv/bin/python ops.py reconcile-recovery --proof-file /absolute/private/owner-review.json
.venv/bin/python ops.py check --live
.venv/bin/python ops.py activate --live
```

Review проверяет соответствие backup manifest и свежего SQLite snapshot, сохраняет
owner attestation receipt и снимает только recovery gate. При изменении БД нужен
новый шаблон. Он не изменяет лимиты/расходы/receipts и не доказывает автоматически
истинность человеческого подтверждения. Без доказательств не снимайте gate.

На новой машине сначала подготовить private runtime через stage, затем restore с
явным quarantine пустой staged DB, установить Disabled agent и повторить review/
аккаунтные проверки. OAuth/Codex login/TCC и путь Python могут требовать повторной
настройки. Не переносите старую venv. Ошибки/незавершённые restoration receipts,
quarantine и backup сохраняйте до завершения сверки; не запускайте две копии бота.

Техническая основа plist сверена с локальными `/bin/launchctl help` и
[Apple launchd.plist](https://github.com/apple-oss-distributions/launchd/blob/main/man/launchd.plist.5).

## Следующие серии отчётов и новые согласованные расходы

Первая настройка остаётся явной в runtime `.env`. После начала работы совокупные
лимиты и model-call policy закреплены в БД. Для следующих недель **не создавайте
новую БД и не меняйте approval ID/лимиты напрямую в `.env`**. Используйте явное
локальное увеличение совокупных потолков. Период можно обозначить в новом ID и
ссылке на решение владельца; календарное обнуление расходов не выполняется.

Завершите текущие задания и остановите runtime. Команды из папки исходников:

```sh
.venv/bin/python ops.py deactivate
.venv/bin/python ops.py budget-template --proposal-file /absolute/private/next-budget.json
```

Шаблон содержит только текущие публичные budget/policy поля, без credentials.
Локально укажите новый уникальный `REA_PILOT_APPROVAL_ID`, проверенные суммарные
USD-потолки за всю историю и согласованную model-call policy. Общий потолок должен
вырасти; распределения и число вызовов нельзя уменьшать. `REA_CODEX_MAX_CALLS`
теперь допускает явное число 2–1000000 за всю БД: резерв × число должен помещаться
в Codex allocation. Это технический максимум, а не рекомендованный бюджет.
До новых calls должны оставаться хотя бы два слота. Никаких рекомендуемых сумм
или реального согласия разработчик не заполнял.

```sh
.venv/bin/python ops.py budget-preview --proposal-file /absolute/private/next-budget.json --proof-file /absolute/private/next-budget-review.json
```

Preview показывает старые/новые суммы, разницу потолков, все удержанные расходы,
число уже использованных model calls, exact policy и владельца. Budget ещё не
меняется. Сверьте реальные тарифы/условия и сохранённые exposures, затем **локально**
заполните в review proof_reference на конкретное решение и четыре подтверждения
`yes`. Остальные поля не редактируйте. Review привязан к исходному proposal,
текущим SQLite/config, private owner и истекает через 24 часа. Изменённый proposal,
устаревшая БД/конфигурация или неполное согласие отвергаются.

```sh
.venv/bin/python ops.py budget-apply --proof-file /absolute/private/next-budget-review.json
.venv/bin/python ops.py check --live
# Только после проверки владельцем:
.venv/bin/python ops.py activate --live
```

Apply не вызывает сеть/модель и не активирует бот. Сохраняются старые approvals,
все расходы, неопределённые actual, offset, jobs, checkpoints и receipts. Старые
jobs не переводятся на новое согласие. Frozen pilot, legacy hold, неизвестный
execution, reserved/inflight/retryable call, незавершённое задание или pending
решение блокируют увеличение до отдельной сверки. Полученный ответ с неизвестной
ценой допускает увеличение, но продолжает удерживать **весь** прежний резерв.
Нельзя выдать изменение потолка за подтверждённую оплату или разморозку.

Между DB commit и заменой config действует `budget-change-required.json`:
preflight и paid boundary блокируются. При прерывании повторите **тот же**
`budget-apply` с исходным review; изменение файла или данных требует расследовать
состояние. Повтор завершает только этот commit, не выдаёт второе согласие.
Уже завершённый review повторно не применяется. Backup незавершённого изменения
отвергается; сначала завершите его. Полный proof и новые лимиты сохраняются в
SQLite events и private receipt, поэтому история входит в обычный backup.
