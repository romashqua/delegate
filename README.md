# local-ai v2

Claude Code (Opus, подписка) работает архитектором: проектирует, пишет спецификации и приёмочные тесты, отвечает на вопросы исполнителей и принимает результат. Код и поиск по кодовой базе делают бесплатные исполнители — headless `claude -p`, направленный через `ANTHROPIC_BASE_URL` на локальную модель или на облако NVIDIA.

| Исполнитель | Где | Модель | Для чего |
|---|---|---|---|
| `mac` | MacBook Pro M2 Max 32 ГБ, по Tailscale | Qwen3.8-27B (UD-Q4_K_XL) | небольшие задачи, ревью |
| `lenovo` | Ubuntu, RTX 4050 6 ГБ + 64 ГБ RAM, по Tailscale | Qwen3.8-Flash-Next (125B MoE, 6B активных) | большие задачи |
| `nvidia` | NVIDIA Build, бесплатно, 40 запросов/мин | GLM-5.3 через LiteLLM-прокси | большие задачи и поиск, только если в репозитории включено облако |

**Рабочее место** — Mac (M3 Max), где работают Claude Code, команда `delegate` и прокси к NVIDIA. Моделей оно не запускает.

**Режимы**
- **В паре** (по умолчанию): ты в сессии Claude Code. Если исполнитель упирается в решение вне спецификации, запуск останавливается со статусом `question`. Claude отвечает через `delegate answer`, и работа продолжается. Ревью и merge делает Claude в сессии.
- **Автономно**: `delegate auto`. Claude по подписке (`claude -p`) сам планирует задачи, отвечает исполнителям и проверяет работу. На выходе ветка и отчёт.

Каждая задача идёт в своём `git worktree` и своей ветке. Ревью делает модель другого семейства. Облако по умолчанию выключено и включается отдельно в каждом репозитории.

## Установка из GitHub

1. **Tailscale на всех трёх машинах**, один аккаунт (как ставить — шаг 1 «Быстрого старта»; на Lenovo его поставит и `lenovo/setup.sh`).
2. **Клон на каждой машине**, строго в `~/local-ai`: этот путь зашит в systemd-сервис Lenovo.
   ```bash
   git clone https://github.com/romashqua/delegate.git ~/local-ai && cd ~/local-ai
   ```
3. **По одной команде на машину, в таком порядке:**
   ```bash
   ./bootstrap.sh workstation      # рабочее место первым: создаёт ключ кластера, cluster.env, шлюз NVIDIA
   ./bootstrap.sh mac-node         # M2 Max: модель, ключ, узел и автозапуск при входе в систему
   ./bootstrap.sh lenovo-node --workstation-ip <tailscale ip -4 рабочего места>   # Lenovo: CUDA, модель, сон, файрвол, сервис
   ./bootstrap.sh workstation --skip-setup --mac-host <имя M2 Max> --lenovo-host <имя Lenovo>   # снова рабочее место
   ```
   Ключ кластера узлы спрашивают сами: на рабочем месте выполни `cat ~/.config/local-ai/api_key` и вставь строку (ввод скрыт). Последнюю команду заменит `delegate status`, если адреса узлов уже вписаны в `cluster.env`. Проверка любой машины — `./bootstrap.sh check`. Повторный запуск безопасен; после `git pull` запусти `./bootstrap.sh <роль>` ещё раз.
4. **Секретов в репозитории нет**: ключи лежат в `~/.config/local-ai`, `cluster.env` — в `.gitignore`. Всё равно делай репозиторий **приватным**: в нём устройство твоего кластера.

Ниже, в «Быстром старте», — те же шаги вручную.

## Быстрый старт

Репозиторий лежит в `~/local-ai` на всех трёх машинах (путь зашит в systemd-сервис Lenovo).

1. **Tailscale на всех трёх**, один аккаунт.
   - Оба Mac: приложение из App Store, войти. На M2 Max включи «Системные настройки → Основные → Общий доступ → Удалённый вход»: по SSH копируется проект.
   - Lenovo: репозиторий Tailscale с проверкой ключа подписи, без `curl | sh`:
     ```bash
     codename=$(. /etc/os-release && echo "$VERSION_CODENAME")
     curl -fsSL -o /tmp/ts.gpg "https://pkgs.tailscale.com/stable/ubuntu/$codename.noarmor.gpg"
     gpg --show-keys /tmp/ts.gpg   # отпечаток: 2596A99EAAB33821893C0A79458CA832957F5868
     sudo install -m 644 /tmp/ts.gpg /usr/share/keyrings/tailscale-archive-keyring.gpg
     echo "deb [signed-by=/usr/share/keyrings/tailscale-archive-keyring.gpg] https://pkgs.tailscale.com/stable/ubuntu $codename main" \
       | sudo tee /etc/apt/sources.list.d/tailscale.list
     sudo apt-get update && sudo apt-get install -y tailscale && sudo tailscale up --ssh
     ```
2. **Рабочее место**: ключ кластера, `cluster.env`, LiteLLM, команда `delegate`, ключ NVIDIA.
   ```bash
   cd ~/local-ai && ./workstation/setup.sh
   ```
   Ключ NVIDIA (необязательно): войди на [build.nvidia.com](https://build.nvidia.com), открой модель GLM-5.3, нажми «Get API Key» и вставь ключ `nvapi-...`, когда скрипт спросит. Позже можно положить его в `~/.config/local-ai/nvidia_key` с правами 600.
3. **Проект и ключ на узлы** (`m2max` и `lenovo` — имена машин в Tailscale):
   ```bash
   for host in m2max lenovo; do
     rsync -a --exclude .venv --exclude cluster.env ~/local-ai/ "$host":local-ai/
     ssh "$host" 'install -d -m 700 ~/.config/local-ai'
     scp ~/.config/local-ai/api_key "$host":.config/local-ai/api_key
     ssh "$host" 'chmod 600 ~/.config/local-ai/api_key'
   done
   ```
4. **Узлы**.
   - M2 Max: llama.cpp, модель (~19 ГБ), шаблон чата. Потом запуск узла:
     ```bash
     ~/local-ai/mac/setup.sh
     ~/local-ai/mac/node.sh up        # слушает свой Tailscale-адрес :8080
     ```
   - Lenovo: CUDA, llama.cpp под sm_89, Flash-Next (~76 ГБ), сервис, запрет сна, файрвол. `<IP-рабочего-места>` — вывод `tailscale ip -4` на рабочем месте.
     ```bash
     ssh lenovo
     ~/local-ai/lenovo/setup.sh --ws-ip <IP-рабочего-места>
     systemctl --user enable --now local-ai-node
     ```
5. **ACL Tailscale**: порт 8080 и SSH на узлах — только с рабочего места. Фрагмент — в разделе «Безопасность».
6. **`cluster.env` на рабочем месте**: впиши адреса узлов из шага 4 (`tailscale ip -4` на M2 Max и на Lenovo). Комментарии в этом файле — только на отдельных строках.
   ```bash
   MAC_NODE=100.x.y.z:8080
   LENOVO_NODE=100.x.y.z:8080
   ```
7. **Прокси NVIDIA** (если есть ключ): `~/local-ai/workstation/gateway.sh up`
8. **Проверка**: `delegate status`
9. **Claude Code**: `~/local-ai/claude/install.sh` подключает skill `local-team` и правило архитектора. Действует с новой сессии.

После перезагрузки M2 Max снова запусти `mac/node.sh up`, а на рабочем месте — `workstation/gateway.sh up`. Lenovo поднимается сам.

## Облако в репозитории

Облако по умолчанию выключено: код уходит только на свои ноутбуки. Чтобы задачи этого репозитория могли идти в NVIDIA, включи облако в нём:

```bash
cd ~/work/my-project
delegate cloud on       # разрешить облако здесь
delegate cloud status
delegate cloud off
```

Рабочие и корпоративные репозитории оставляй без облака: политика хранения данных у NVIDIA Build не ясна, сервис позиционируется для прототипов.

## Команды

Обычно `delegate` вызывает сам Claude по протоколу из skill `local-team`. Вручную:

```bash
delegate status                                   # живые исполнители, облако в этом репозитории
delegate ask "где проверяется подпись вебхука?"   # поиск только на чтение, ответ со ссылками file:line
delegate ask "как устроен кэш?" --backend lenovo  # выбрать исполнителя

delegate run --spec /tmp/billing.md --scope src/billing/ tests/billing/ \
  --read docs/billing-design.md --test "pytest -q tests/billing" --size big
#   --worker mac|lenovo|nvidia     кто пишет код (по умолчанию выбор по --size и политике репозитория)
#   --reviewer ...                 кто ревьюит
#   --fix-rounds N                 раунды исправлений по замечаниям
#   --questions session|claude     на вопросы исполнителя отвечает сессия или claude -p
#   --arbiter session|claude       кто принимает итоговое решение

delegate answer <RUN_ID> "суммы в Decimal, не float"   # ответ на status=question, работа продолжается
delegate auto --goal goal.md --test "pytest -q" --max-parallel 2
delegate merge <RUN_ID> --squash
delegate clean <RUN_ID>              # убрать worktree и ветку одного запуска
delegate clean --done                # убрать все завершённые
delegate stats --since 7             # статистика по исполнителям, JSON
delegate ui                          # веб-панель со статистикой: http://127.0.0.1:8765/
```

`delegate ui` поднимает локальную панель только для чтения:
- узлы: живы ли и сколько слотов занято;
- активные запуски;
- за выбранный период (24 ч / 7 / 30 / 90 дней, фильтр по репозиторию): запуски по дням и исходы по исполнителям, ревьюеры, `ask` и разведка, последние запуски.

Узлы обновляются каждые 5 с, статистика — каждые 30 с. Браузер открывается сам по ссылке вида `http://127.0.0.1:8765/#token=…`. С `--no-open` ссылку надо скопировать из терминала. `--port N` меняет порт. Остановить — Ctrl+C.

Защита:
- сервер слушает только `127.0.0.1` и принимает только GET;
- отвечает только на `Host: 127.0.0.1`/`localhost` (защита от DNS rebinding);
- отказывает запросам, которые браузер помечает как cross-site;
- `/api/*` требует токен, который создаётся заново при каждом запуске и нигде не сохраняется. Без токена тестовые команды в песочнице могли бы прочитать по HTTP метаданные чужих запусков, закрытые для них на диске;
- в NVIDIA сервер не ходит.

Статусы в JSON-отчёте:

| Статус | Что делать |
|---|---|
| `ok` | посмотреть дифф ветки, `delegate merge` |
| `unverified` | изменения есть, тестов не было: проверить самому |
| `unreviewed` | ревьюер не ответил: ревью за тобой |
| `review_concerns` | оценить замечания ревьюера |
| `tests_failed`, `no_changes` | уточнить спецификацию и запустить снова |
| `scope_violation` | не мержить: правки вне `--scope` |
| `question` | ответить `delegate answer RUN_ID "..."` |
| `cluster_down` | поднять узлы или сделать самому |
| `needs_human` | решение за человеком |
| `error` | смотреть текст ошибки |

## Автопилот

Цели ставятся в очередь, автопилот выполняет их по одной без человека. Каждая цель — это `delegate auto`: разведка, план Claude, задачи на узлах (по одной на узел), полный прогон тестов и финальное ревью Claude. В твою ветку автопилот ничего не вливает: итог лежит в ветке `local-ai/auto-…`, влить можно только `delegate merge`.

```bash
cd ~/my-project                                         # цель относится к текущему репозиторию
delegate queue add --goal goal.md --test "pytest -q"    # --budget N: вызовов Claude на цель (1-100, по умолчанию 12)
delegate queue ls                                       # все цели: queued, running, done, failed, cancelled
delegate queue rm <GOAL_ID>                             # снять цель, пока она в очереди

delegate autopilot --once                               # разобрать очередь и выйти
workstation/autopilot.sh install                        # LaunchAgent: стартует при входе, перезапускается при падении
workstation/autopilot.sh status|logs|uninstall

delegate auto --goal goal.md --budget 8                 # одна цель сразу, без очереди
delegate resume <AUTO_ID>                               # продолжить прерванный auto
```

Как это устроено:
- **Если узел не справился** (сбой, пустой результат, правки вне scope, отказ арбитра, кластер лежит), задачу пишет сам Claude. Он работает в новом worktree, правит и создаёт файлы только в scope и не запускает команд. Потом идут обычные проверки scope, коммит и тесты в песочнице. Если тесты красные, у него есть ещё одна попытка с хвостом теста. Задачу без теста, сделанную Claude, автопилот сам не вливает: она получает `needs_human`.
- **Бюджет.** План и финальное ревью выполняются всегда. Задача, которая стартует после исчерпания бюджета, идёт без Claude: без ответов на вопросы и без арбитра. Передача задачи Claude тоже только в пределах бюджета. Превысить бюджет могут лишь задачи, которые уже шли в момент исчерпания.
- **Сбой и перезагрузка.** id запуска записывается в цель до начала работы. Новый автопилот продолжает такую цель с плана и уже влитых задач (`MAX_RESUMES = 2`). Ошибка в коде delegate не считается прерыванием: такая цель получает `failed` и не перезапускается по кругу.
- **Уведомления** приходят по каждой цели: macOS всегда, Telegram — если настроен. В тексте нет путей и сырого вывода инструментов. Чтобы включить Telegram, положи токен бота в Keychain: `security add-generic-password -a "$USER" -s local-ai-tg-token -w`. Id чата задай в `LOCAL_AI_TG_CHAT` или в `~/.config/local-ai/tg_chat`.
- **Шаг локальной модели** по умолчанию ограничен 3600 с (`--timeout`). На задачах с модулем и тестами узлы думают 20–30 минут до первой правки.

## Настройка узлов

**M2 Max** — переменные окружения для `mac/node.sh up`, например `CTX=131072 ~/local-ai/mac/node.sh up`:

| Переменная | По умолчанию | Зачем |
|---|---|---|
| `BIND` | `tailscale` | `local` — слушать только 127.0.0.1 (проверка на самом узле) |
| `CTX`, `SLOTS` | `65536`, `2` | контекст делится между слотами: 2 × 32K. 2 × 64K — только с поднятым лимитом GPU |
| `KV_TYPE` | `q8_0` | тип KV-кэша; `f16` точнее, но вдвое больше |
| `REASONING` | `medium` | `none`, `low`, `medium`, `xhigh`: глубина рассуждений Qwen3.8 |
| `MTP` | `0` | `1` — экспериментальное ускорение draft-mtp (+1.4 ГБ) |
| `CACHE_RAM`, `CTX_CHECKPOINTS` | `1024`, `4` | кэш промптов (МиБ) и контрольные точки на слот |

Лимит памяти GPU (по желанию, нужен для 2 × 64K и `MTP=1`): `mac/setup.sh wired-limit` ставит `iogpu.wired_limit_mb` = RAM − 6 ГБ (26624 на 32 ГБ) и закрепляет его LaunchDaemon'ом. Вернуть: `mac/setup.sh wired-limit off`.

**Lenovo** — через `systemctl --user edit local-ai-node`, затем `systemctl --user restart local-ai-node`:
```ini
[Service]
Environment=MODEL_CHOICE=fast
```

| Переменная | По умолчанию | Зачем |
|---|---|---|
| `MODEL_CHOICE` | `flash-next` | `fast` — Qwen3.6-35B-A3B (быстрее, слабее), `laguna` — Laguna S 2.1 (запасной). Сначала скачай: `LENOVO_MODELS="flash-next fast laguna" lenovo/setup.sh` |
| `CTX`, `SLOTS` | `131072`, `2` | 2 × 64K |
| `KV_TYPE`, `REASONING` | `q8_0`, `medium` | как на Mac; `REASONING` — только для Flash-Next |
| `N_CPU_MOE` | авто (`--fit`) | ручная раскладка экспертов: 48 — все в RAM, меньше — часть в VRAM |
| `THREADS` | по одному на P-ядро, с привязкой (`CPU_PIN=0` — без неё) | потоки CPU генерации |
| `UBATCH` | 1024 | физический батч: больше — быстрее prefill, но меньше экспертов в VRAM |
| `FIT_TARGET` | 128 | запас VRAM для `--fit`, МиБ |
| `CPU_PL1_W` (для `power.sh apply`) | 45 | долговременный лимит мощности CPU, Вт: прошивка T14p ставит 25 |
| `CACHE_RAM`, `CTX_CHECKPOINTS` | `2048`, `8` | кэш промптов (МиБ) и контрольные точки на слот |

Слоты узлов должны совпадать с `MAC_SLOTS` и `LENOVO_SLOTS` в `cluster.env`.

## Память, скорость, диск

**M2 Max 32 ГБ, 400 ГБ/с.** GPU по умолчанию может занять ~22.9 ГБ. Веса 17.6 ГБ + KV-кэш q8_0 (34 КБ на токен) + состояние DeltaNet 0.15 ГБ на слот + буферы ~0.7 ГБ:
- 2 × 32K — ~20.8 ГБ, влезает без настроек;
- 2 × 64K — ~23.1 ГБ, нужен `wired-limit`.

Скорость: потолок 400 ГБ/с ÷ 17.6 ГБ ≈ 22 ток/с, на деле 12–16 без MTP.

**Lenovo, Flash-Next IQ3_XXS.** Модель из двух шардов:
- шард 1 (47.0 ГБ) — веса. Плотные слои ~2.5 ГБ и KV-кэш (~2 ГБ на 2 × 64K) идут в 6 ГБ VRAM, `--fit` раскладывает сам. Эксперты (~44.5 ГБ) живут в RAM;
- шард 2 (28.8 ГБ) — n-gram-таблица. Она отображается с NVMe (`--load-mode mmap --lazy-mode on`) и читается построчно, горячие строки оседают в кэше страниц.

Бюджет RAM: эксперты ~44.5 ГБ + буферы и контрольные точки ~2.5 ГБ + кэш промптов 2 ГБ + система ~3 ГБ ≈ 52 ГБ из 64. Остаток идёт под кэш n-gram-таблицы. Поэтому `--no-mmap` (в llama.cpp 0.5 это `--load-mode none`) и `mlock` нельзя: таблица целиком легла бы в RAM. Ожидаемо 10–18 ток/с (оценка, не замер).

Laguna (57.6 ГБ) занимает почти всю RAM: с ней ставь `CACHE_RAM=0`.

**Диск** (`~/models` на NVMe, перед загрузкой скрипты проверяют свободное место с запасом 5 ГБ):
- M2 Max: ~19 ГБ модель, бюджет 20–45 ГБ;
- Lenovo: Flash-Next 75.8 ГБ, Laguna 57.6 ГБ, Qwen3.6-35B-A3B 22.4 ГБ, всего 155.8 ГБ, плюс CUDA ~7 ГБ;
- рабочее место: LiteLLM ~0.5 ГБ.

## Сон и экран

Узлы не должны засыпать, пока работают.

**M2 Max.** Пока работает `mac/node.sh up`, `caffeinate -dimsu` не даёт уснуть системе и погаснуть экрану (крышка открыта). `node.sh down` его останавливает. По желанию:
```bash
sudo pmset -c sleep 0 displaysleep 0 disksleep 0   # от сети: не спать и не гасить экран
sudo pmset -a disablesleep 1                       # не спать и с закрытой крышкой
```
С `disablesleep 1` закрытый Mac в сумке не уснёт и перегреется. Отмена: `sudo pmset -a disablesleep 0`, `sudo pmset -c sleep 1 displaysleep 10 disksleep 10` (или `sudo pmset restoredefaults`).

**Lenovo.** `lenovo/setup.sh` вызывает `lenovo/power.sh apply`:
- маскирует `sleep`, `suspend`, `hibernate` и `hybrid-sleep`;
- в `/etc/systemd/logind.conf.d/local-ai.conf` велит игнорировать закрытие крышки;
- в GNOME отключает гашение, затемнение и сон по простою.

Проверка: `lenovo/power.sh status`. Отмена всего: `lenovo/power.sh undo`.

Обёртки `systemd-inhibit --what=sleep` в сервисе нет. У пользовательской службы без сессии polkit не даёт такую блокировку (`inhibit-block-sleep`: `allow_any=no`), и служба не стартовала бы. Маскировка целей сна надёжнее: она блокирует и крышку, и root.

## Неполадки

- **M2 Max не стартует**: `mac/node.sh logs`. Не хватает памяти — уменьши `CTX` или подними `wired-limit`. С `MTP=1` не стартует — выключи MTP.
- **HTTP 500 «System message must be at the beginning»**: не применился исправленный шаблон. `node.sh` и `serve.sh` проверяют его sha256 при каждом старте; переустанови `setup.sh`.
- **Lenovo не отвечает**: `ssh lenovo journalctl --user -u local-ai-node -n 50`.
- **Lenovo падает при обработке длинного промпта** (CUDA `MUL_MAT_ID failed`, llama.cpp #29847): попробуй `UBATCH=256` или `MODEL_CHOICE=fast`.
- **Lenovo медленный**: `free -g` — если RAM не хватает, n-gram-таблица постоянно читается с диска. Уменьши `CACHE_RAM` и `CTX`.
- **`delegate status`: HTTP 401** — ключи на машинах различаются, скопируй заново (шаг 3). **Нет соединения** — проверь ACL и `sudo ufw status numbered` на Lenovo.
- **Прокси NVIDIA**: `workstation/gateway.sh logs`.
  - 429 — превышен лимит 40 запросов в минуту.
  - 451 — сервис недоступен из этой сети или региона (так отвечал 2026-10-02 при проверке из сети автора). Без NVIDIA работают `mac` и `lenovo`.
  - Если GLM-5.3 исчезнет из каталога, прокси сам переключится на GLM-5.2.
- **Ключ отвергнут «права 644, нужно 600»**: `chmod 600 <файл>`.

## Безопасность

- **Ключи** лежат в `~/.config/local-ai`: каталог 700, файлы 600. Скрипты отказываются работать с ключом, если у него другие права, это симлинк или он чужой. Ключ кластера один на оба `llama-server` и на прокси.
- **llama-server** отвечает только с ключом.
  - Слушает только Tailscale-адрес узла.
  - Веб-интерфейс выключен, `--tools` не включается, CORS — только localhost.
  - Окружение очищено: `LLAMA_ARG_*`, облачные ключи и прочие переменные профиля в сервер не попадают.
- **LiteLLM** слушает только 127.0.0.1.
  - Ключ NVIDIA попадает только в окружение процесса прокси, не в argv.
  - Админка и swagger выключены, тексты запросов в лог не пишутся, карта цен не скачивается.
- **Логи и pid-файлы** создаются с umask 077 в `~/.local/state/local-ai` (700).
- **Файрвол Lenovo** (`lenovo/firewall.sh <IP>`, повторный запуск заменяет правила): ufw пускает на 8080 только рабочее место.
  - По умолчанию tailscaled ставит в начало `INPUT` правило «принять всё с tailscale0», и ufw такой трафик не видит. Поэтому скрипт переводит Tailscale в `--netfilter-mode=nodivert`.
  - Tailscale SSH обслуживает сам tailscaled, на него это не влияет.
  - Откат: `sudo tailscale set --netfilter-mode=on`, правила `local-ai` удаляются через `sudo ufw status numbered` и `sudo ufw delete N`.
- **ACL Tailscale** — главная защита. Фильтр применяет tailscaled на самом узле, в том числе на M2 Max, где ufw нет. Admin console → Access controls:
  ```jsonc
  {
    "grants": [
      // только рабочее место -> оба узла: llama-server и SSH
      {"src": ["100.64.0.1"], "dst": ["100.64.0.3", "100.64.0.2"], "ip": ["tcp:8080", "tcp:22"]},
      // ...остальные твои правила. Общее {"src": ["*"], "dst": ["*"], "ip": ["*"]} убери или сузь,
      // иначе оно снова откроет 8080 и SSH всем устройствам
    ],
    "ssh": [
      // Tailscale SSH на Lenovo: только свои устройства; по сети порт 22 открыт только рабочему месту
      {"action": "accept", "src": ["autogroup:member"], "dst": ["autogroup:self"], "users": ["autogroup:nonroot"]},
    ],
  }
  ```
  `100.64.0.1` — рабочее место, `100.64.0.3` — M2 Max, `100.64.0.2` — Lenovo; подставь свои адреса из `tailscale ip -4`.
- **Цепочка поставок**: всё закреплено в `versions.env` — тег и коммит llama.cpp, коммиты моделей и шаблона, sha256 загрузок, отпечаток ключа Tailscale, версии Python-пакетов. Исправленный chat template проверяется по sha256 при каждом старте узла: подменённый шаблон — это постоянная prompt-инъекция.

## Версии

Все значения — в `versions.env`, проверены 2026-10-02.

| Что | Закреплено | Как проверяется |
|---|---|---|
| llama.cpp | `v0.5.0` = `7fe450e19305b828c199d602c23a8337aaa1f03b` | Lenovo: сборка тега, затем сверка коммита. M2 Max: Homebrew, если `llama-server --version` ≥ 0.5.0, иначе сборка того же тега. Содержит Flash-Next (PR #27742) и `/v1/messages` |
| Qwen3.8-27B | `unsloth/Qwen3.8-27B-GGUF@4ca72078…` | `hf download --revision`, размеры файлов |
| Qwen3.8-Flash-Next | `ISTA-DASLab/Qwen3.8-Flash-Next-GSQ-RCO-GGUF@ed59f920…` | то же |
| Qwen3.6-35B-A3B | `unsloth/Qwen3.6-35B-A3B-GGUF@a483e9e6…` | то же |
| Laguna S 2.1 | `unsloth/Laguna-S-2.1-GGUF@750f92f9…` | то же |
| Chat template | `froggeric/Qwen-Fixed-Chat-Templates@855bffc4…` (v22.5) | sha256 при загрузке и каждом старте |
| LiteLLM | `1.103.1` (не 1.82.7/1.82.8) | `uv tool install`, зависимости не новее `PY_EXCLUDE_NEWER` |
| huggingface_hub | `1.33.0` | `uvx`, то же ограничение по дате |
| uv (Lenovo) | `0.12.21` | sha256 архива |
| cuda-keyring | `1.1-1` для Ubuntu 22.04/24.04/26.04 | sha256 по версии Ubuntu |
| Tailscale (Lenovo) | apt-репозиторий | отпечаток ключа `2596A99E…5F5868` |

Чтобы обновить пин:
1. Возьми новый тег или коммит. Для моделей — `curl -s https://huggingface.co/api/models/<repo>`, поле `sha`.
2. Сверь размеры файлов: `.../tree/main?recursive=true`. Они записаны в `mac/setup.sh` и `lenovo/models.sh`.
3. Для загрузок посчитай sha256.
4. Поменяй `versions.env` и запусти `setup.sh`.

## Тесты

```bash
cd delegate && uv run --with pytest pytest -q
```
