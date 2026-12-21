# AI - Visual Driver для работы нейросети в вашем компьютере

ии desktop-агент

Нейросеть управляет системой c помощью мыши и клавиатуры, также есть другие инструменты, такие как командная строка.

AI Управление рабочим столом ubuntu(проверено на ubuntu 22)

AI Управление рабочим столом windows(идёт разработка драйвера над windows 10)

Надеюсь эта разработка упростит жизнь обычному сотруднику, а не лишит его работы.

Нейросеть управлеят GUI через X11/Xorg с визуальным циклом агента, координатной сеткой 0..1000 и API.
Координатная сетка имеет промежуточные линии через 50 единиц и более заметные основные линии с подписями через 100.

Агент работает. Это четвёртая, рабочая версия, которую удалось написать максимально нативно.

## Установка

Требуется Python 3.10+ и Ubuntu 22.04. Установите системные зависимости и Python-пакеты:

```bash
sudo apt update
sudo apt install -y python3-tk python3-dev scrot xclip python3-venv wmctrl xdotool
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

`scrot` оставлен в списке совместимости PyAutoGUI; захват изображения выполняется через `mss`.
`wmctrl` используется для перечисления/фокусировки окон, а `xdotool` — как fallback для активации окна, если `wmctrl` недоступен.

## Центральный сервер и несколько агентских узлов

PostgreSQL и веб-панель работают на центральном компьютере; агентские компьютеры подключаются к нему исходящими HTTP-запросами. PostgreSQL не нужно открывать в LAN. Центральный сервер хранит `DATABASE_URL`, ключ VLM (`api.key` или `OPENAI_API_KEY`), `OPENAI_BASE_URL`, `MODEL_NAME` и системный промпт. Узлы получают только персональный `AGENT_NODE_TOKEN`, скриншоты и действия; они не содержат API-ключ и не обращаются к VLM напрямую. Для доступа из другой сети настройте HTTPS reverse proxy и firewall.

На центральном Ubuntu-сервере установите и подготовьте PostgreSQL или запустите сборку в docker.

```bash
sudo apt install -y postgresql
sudo -u postgres psql
```

В psql создайте отдельную учетную запись и БД, заменив пароль на длинный случайный:

```sql
CREATE ROLE visual_driver_app LOGIN PASSWORD 'replace-with-a-long-random-password';
CREATE DATABASE visual_driver OWNER visual_driver_app;
\q
```

На центральном хосте используйте `.env.central.example` как шаблон `.env` и задайте `DATABASE_URL`, `ADMIN_USERNAME` и длинный `ADMIN_PASSWORD`. Не копируйте `DATABASE_URL` на узлы. Затем установите зависимости, примените миграции и запустите сервер:

```bash
source .venv/bin/activate
pip install -r requirements.txt
./start.sh migrate
./start.sh server
```

Откройте `http://<LAN_IP_ЦЕНТРАЛЬНОГО_СЕРВЕРА>:8080`; LAN IP выводится при запуске. Браузер запросит Basic Auth, используйте `ADMIN_USERNAME` и `ADMIN_PASSWORD`. Создайте узел кнопкой `+ Узел` и сохраните показанный токен: он отображается только один раз.

Рекомендуемый способ подключения нового компьютера описан в разделе автоустановщика ниже. Для ручной настройки скопируйте `.env.node.example` в `.env.node`, задайте `SERVER_URL`, `AGENT_NODE_NAME`, выданный `AGENT_NODE_TOKEN`, `DISPLAY` и `XAUTHORITY`, затем запустите `./start.sh node`. Не добавляйте на узел `OPENAI_API_KEY`, `api.key`, `MODEL_NAME` или `OPENAI_BASE_URL`: VLM inference выполняется только центральным сервером. Worker использует авторизованные `poll`/`decide`/`result`/`complete` endpoints и хранит локальные результаты для повторной отправки при временном разрыве связи.

Схема создается Alembic-миграциями (`./start.sh migrate`); для изолированных тестов можно включить `AUTO_CREATE_TABLES=true`. Перед production-эксплуатацией храните резервные копии БД и задайте политику очистки `data/artifacts`. Папка `data/` содержит изображения с экранов и исключена из Git.

## Быстрый старт через Docker Compose

Docker Compose запускает PostgreSQL 16 и веб-панель с автоматическим применением Alembic-миграций. На центральном компьютере установите Docker Engine и Compose plugin, затем из корня проекта выполните:

```bash
./start.sh docker-up
```

При первом запуске скрипт создает `.env` из серверного шаблона при необходимости и добавляет случайные `POSTGRES_PASSWORD` и `ADMIN_PASSWORD`, не перезаписывая уже заданные значения. Сохраните выведенный пароль панели. Сервис публикуется на `${WEB_PORT:-8080}`; адрес по локальному IP и учетные данные печатаются после запуска. База доступна только внутри Compose-сети, данные хранятся в volume `postgres_data`, скриншоты — в `data/artifacts`.

В панели откройте **Настройки сервера** и задайте модель, OpenAI-compatible(Gemeni / Gpt) URL и API key. Ключ сохраняется только в `api.key` сервера (права `0600`); настройки модели сохраняются в серверном `.env`. Эти файлы смонтированы в контейнер сервера и не передаются сервису бота или узлам.

VLM-запросы сервера используют `VLM_PROXY`, если он задан; далее проверяются `OPENAI_PROXY`, стандартные `HTTPS_PROXY`/`HTTP_PROXY`/`ALL_PROXY`, и в последнюю очередь существующий `TELEGRAM_PROXY`. Поэтому при уже настроенном в проекте Telegram proxy отдельная настройка не требуется. Proxy применяется только к исходящим обращениям сервера к VLM.

Нажмите **＋ Узел**, введите имя, в том числе кириллицей (например, `дом1`), и создайте его. Панель покажет команду вида `curl -fsSL "http://<сервер>/install/<имя>?token=<NODE_TOKEN>" | bash`. Выполните её в пользовательской X11-сессии Ubuntu: скрипт установит системные и Python-зависимости, развернет минимальный bundle без LLM-кода/ключей и создаст `systemd --user` unit `visual-driver-node.service`. Панель также позволяет повторно подготовить подключение существующего узла; это перевыпускает его токен и требует переустановить/перезапустить worker с новой командой.

Узел регистрируется автоматически. Службой можно управлять командами `systemctl --user status visual-driver-node.service`, `systemctl --user restart visual-driver-node.service` и `systemctl --user stop visual-driver-node.service`. Логи: `journalctl --user -u visual-driver-node -f`. Установщик включает linger, если `loginctl` доступен; `DISPLAY` и `XAUTHORITY` записываются из графической сессии, в которой запущен установщик. Узлам из других компьютеров в LAN нужен сетевой доступ к порту панели; не публикуйте PostgreSQL.

Управление контейнерами: `./start.sh docker-logs` показывает логи сервера, `./start.sh docker-down` останавливает Compose без удаления сохраненных данных. Опциональный headless-узел с Xvfb запускается командой `docker compose --profile headless-node up -d --build headless-node`; предварительно задайте в корневом `.env` корректные `AGENT_NODE_NAME`, `AGENT_NODE_TOKEN` (токен зарегистрированного узла) и необходимые настройки модели. Не используйте один токен одновременно для headless- и реального узла.

## X11/Xorg

Драйвер рассчитан на X11. Для переключения с Wayland выйдите из системы, на экране входа нажмите значок шестеренки, выберите **Ubuntu on Xorg**, затем войдите снова. Убедитесь, что `echo $XDG_SESSION_TYPE` выводит `x11` и задана переменная `DISPLAY`.

В headless CI установите Xvfb и запустите команду через виртуальный дисплей:

```bash
sudo apt install xvfb
XVFB=1 xvfb-run -a -s "-screen 0 1920x1080x24" python -m visual_driver.agent_loop "Откройте текстовый редактор"
```

Для PyAutoGUI также можно использовать `xvfb-run -a pytest` для тестов, требующих GUI; обычные unit-тесты моки используют и реальный дисплей не требуют.

## Конфигурация и запуск

Ключ Gemini можно хранить в корневом файле `api.key` (одна строка). Этот файл приоритетнее `OPENAI_API_KEY` и уже исключен из Git через `.gitignore`. По умолчанию используется Google AI Studio OpenAI-compatible endpoint `https://generativelanguage.googleapis.com/v1beta/openai/` и модель `gemini-3.5-flash-lite`. Скрипт `test_gemini.py` использует нативный `generateContent` API (`https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent`), а не OpenAI-compatible API, поэтому эти URL не взаимозаменяемы.

```dotenv
OPENAI_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai/
MODEL_NAME=gemini-3.5-flash-lite
MAX_STEPS=20
MONITOR_INDEX=1
```

Для OpenAI или Luna 6 переопределите endpoint и модель в `.env`; если в `api.key` находится не тот ключ, задайте API key через `OPENAI_API_KEY` только после удаления/переименования `api.key`:

```dotenv
OPENAI_BASE_URL=https://api.openai.com/v1
MODEL_NAME=gpt-4o-mini
MAX_STEPS=20
```

Для Luna 6 укажите `OPENAI_BASE_URL` и `MODEL_NAME` своего OpenAI-compatible сервера. Gemini-запросы автоматически используют `tool_choice=auto`, очищенные function-схемы и изображения без `detail`; для других совместимых API остаются OpenAI-параметры.

Запуск через управляющий скрипт (команда `start` показывает лог в реальном времени и остается активной; Ctrl+C останавливает агента):

```bash
chmod +x start.sh
./start.sh start "Откройте текстовый редактор"
./start.sh status
./start.sh stop
./start.sh restart
```

`restart` без аргумента повторяет последнюю цель, заданную через `start`. Для отдельного управления используйте `status` или `stop` во второй консоли. Логи записываются в `visual_driver.log`. Для прямого запуска используйте `python -m visual_driver.agent_loop "Выполните задачу в GUI"`. Для безопасности перемещение курсора в левый верхний угол активирует PyAutoGUI FAILSAFE.

`MONITOR_INDEX` выбирает экран по фактическому списку MSS: `0` — объединенная область всех экранов, `1` и далее — отдельные мониторы. Порядок отдельных дисплеев зависит от X11/MSS, поэтому сверяйте индексы с выводом `python3 test_mouse.py`, а не с номерами мониторов в настройках Ubuntu. В текущей проверенной сессии верхний монитор имеет индекс `2` и `top=0`, нижний — индекс `1` и `top=1080`; центр нижнего монитора 1920x1080 будет `(960, 1620)`.

Проверка X11-управления курсором без вызова модели: `python3 test_mouse.py`. Скрипт читает `.env`, печатает геометрию выбранного монитора и плавно перемещает курсор в его центр по сетке `(500, 500)`.

## Telegram

На Docker-сервере бот запускается отдельным фоновым сервисом `bot` вместе с `./start.sh docker-up`. Укажите **новый, не опубликованный** токен в `TELEGRAM_BOT_TOKEN`, разрешенные ID в `TELEGRAM_ALLOWED_USER_ID`, затем перезапустите сервис командой `docker compose up -d --build bot`. Токен из переписки/скриншота нужно отозвать через BotFather (`/revoke`) и заменить. Для сети через HTTP proxy укажите `TELEGRAM_PROXY=http://user:password@host:port`. Пока `TELEGRAM_ALLOWED_USER_ID` пуст, бот не принимает GUI-команды: отправьте `/start`, возьмите показанный Telegram user ID, внесите его в `.env` и перезапустите бот-сервис. Можно указать несколько ID через запятую. Бот использует `ADMIN_PASSWORD` для авторизации на центральном API и не нуждается в доступе к экрану внутри контейнера.

Текстовые сообщения бота ставят задачи на активный узел через API центрального сервера. Если нужно закрепить задачи за конкретным зарегистрированным узлом, задайте `BOT_DEFAULT_NODE_NAME`; иначе выбирается активный узел, а при его отсутствии для обычной задачи — первый зарегистрированный узел. Команда `/screen` запрашивает свежий снимок у активного узла, `/stop` посылает запрос остановки текущей задачи. GUI-узел должен быть запущен отдельно на машине с X11, например `./start.sh node`.

Для отдельной проверки соединения без отправки сообщений запустите `.venv/bin/python test_telegram.py`. Скрипт проверяет `getMe`, выводит имя бота при успехе и не печатает токен или пароль proxy.

Разрешенному пользователю доступны `/start`, `/help`, `/screen`, `/stop` и запуск задачи обычным текстовым сообщением. Во время задачи статус обновляется в чате, есть кнопка остановки; после завершения бот отправляет чистый скриншот без сетки. `/stop` прерывает цикл между API-вызовами/действиями; уже выполняющийся запрос к модели сначала должен завершиться.

## Интеграция с Kilo Code (MCP)

MCP-сервер работает через stdio и предоставляет инструменты `run_gui_task`, `take_screenshot`, `list_open_windows`, `focus_app`, `gui_click` и `gui_type_text`. Логи направляются в stderr и `mcp_server.log`; stdout зарезервирован для MCP JSON-RPC.

Установите зависимости в виртуальное окружение (`.venv/bin/pip install -r requirements.txt`), затем выполните `./start.sh mcp-config`. Вставьте выведенный JSON в настройки MCP Kilo Code. Конфигурация запускает `visual_driver.mcp_server` выбранным интерпретатором `.venv`, передает `DISPLAY`, `XAUTHORITY` и `PYTHONPATH`. Сервер загружает `.env` из корня проекта независимо от cwd.

## Проверки

Проверка обмена данными с Gemini API (ключ хранится в `api.key`, модель по умолчанию `gemini-3.5-flash-lite`):

```bash
python3 test_gemini.py
```

Для выбора другой модели задайте `GEMINI_MODEL`, например `GEMINI_MODEL=gemini-2.5-flash python3 test_gemini.py`.

```bash
pytest -q
```
С уважением, разработчик: @nezatykaev
