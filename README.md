# DataLabs для «Пульса»

Ноутбуки Jupyter в «Пульсе» — для владельца и для агентов.

- **В «Файлах»** `.ipynb` открывается в Jupyter прямо в панели просмотра: ячейки, вывод, графики, запуск
  («Развернуть» — на всё окно). На телефоне — просмотр. «Создать ▾ → Ноутбук» — новый из шаблона.
- **JupyterLab** — пункт меню «DataLabs»: вкладки, файловый браузер по всем «Файлам», консоль, терминал,
  русский интерфейс, тема как у Пульса.
- **Агенты** считают в живом ядре Python (`pulse datalabs exec`), собирают из выполненных ячеек ноутбук для
  владельца (`save`), выполняют готовые ноутбуки с параметрами (`run`, papermill), читают их текстом (`read`),
  выгружают в HTML, PDF, py, md (`export`).
- **Отчёты по расписанию** — задание планировщика с `pulse datalabs report`: копия ноутбука выполняется с
  параметрами, выгружается в HTML/PDF в папку отчётов, владельцу приходит ссылка в Telegram и Пульс.
- **Гостевой вход** — коллеге без доступа к Пульсу: логин и пароль в Jupyter на одну папку «Файлов», со сроком
  и отзывом (`pulse datalabs guest create|list|revoke`).

## Как устроено

- Docker-образ на `quay.io/jupyter/scipy-notebook` (pandas, numpy, scipy, scikit-learn, statsmodels, matplotlib,
  seaborn, openpyxl, ipywidgets) плюс polars, duckdb, plotly, pyarrow, papermill, nbconvert (PDF — Chromium).
  `%pip install` из ноутбука ставит пакеты в данные плагина — они переживают перезапуск и обновление.
- В контейнере — Jupyter Server (JupyterLab + Notebook 7) на 127.0.0.1 и сервер плагина. Страницы Jupyter
  открываются на адресе Пульса (`/plugin-apps/datalabs/jupyter/…`, право `embed`) за сессией владельца; токен
  Jupyter подставляет прокси плагина, в браузер он не уходит. Прокси пускает только Пульс и процессы сервера
  (проверка Host и Origin) — страница чужого сайта в другом браузере на сервере до ядра не дотянется.
- Корень Jupyter — все «Файлы» владельца (право `files:mount`, контракт 1.11): каталог, карточки, хранилища `@…`
  — то же дерево, что у агентов. Рабочая папка ядра — папка ноутбука, корень — `os.environ["PULSE_FILES"]`.
  Контрольные точки Jupyter — в данных плагина, а не папками `.ipynb_checkpoints` по «Файлам».
- Контейнер — в своей сети (`runtime.network: isolated`): интернет есть, сервисы сервера (Mongo, порты
  127.0.0.1) коду ноутбука не видны; лимит — 2 ГБ памяти и 2 CPU на все ядра. Токен и секреты плагина в
  окружение ядер не попадают.
- Ядра агентов — обычные ядра Jupyter (сессии «агент: <имя>»): владелец видит их в JupyterLab; простаивающие
  останавливаются (`kernel_idle_minutes`).

## Гостевой вход

`pulse datalabs guest create --login ivan --root "учёба/нир" --days 7` — пароль (показывается один раз) и адрес
входа `https://<адрес Пульса>/plugin-apps/datalabs/guest/`. Гость входит без Пульса и работает в JupyterLab и
Notebook 7: смотрит, правит, запускает ноутбуки своей папки.

- Путь `/guest/` — публичный (`embed.public_paths`): до плагина доходит без сессии владельца, дальше пускает сам
  плагин. Пароли — PBKDF2-SHA256 в данных плагина (`guests.json`), открытым текстом нигде не хранятся.
- Cookie прокси Пульса до плагина не пропускает, поэтому сессия — случайный ключ в адресе
  (`/guest/s/<ключ>/lab`); в базе — его sha256. Ключ живёт до 12 ч простоя, до срока гостя или до отзыва; адрес
  с ключом — как пароль, пересылать его нельзя. Перебор: 5 неверных паролей на логин (30 на всех) за 15 мин —
  вход закрыт на 15 мин.
- У гостей своей папки — свой Jupyter Server (корень — папка, без терминала, без установки расширений), свои ядра:
  nice 15, 2 потока BLAS, предел памяти на ядро `guest_memory_mb` (1024 МБ; numpy с OpenBLAS сам занимает ~300).
  Страница Jupyter переписывается: адрес с ключом вместо внутреннего, токен Jupyter вырезан. Сервер гостей
  останавливается, когда активных гостей папки не осталось.
- `guest revoke` закрывает доступ сразу: сессии удаляются, открытые WebSocket ядер рвутся.
- **Граница.** Папка ограничивает файлы в Jupyter, но не код: ядро гостя работает в том же контейнере, что и
  ядра владельца, и технически может прочитать все «Файлы» и данные плагина (в том числе его токен из окружения
  процессов). Гостевой вход — для доверенных людей, на короткий срок. Отдельный контейнер на гостя — вне этой
  версии.

## Команды агентов

```bash
pulse datalabs exec --code '…' [--session S] [--cwd ПАПКА] [--timeout 300] | --code_file ПУТЬ
pulse datalabs sessions | save --path P.ipynb [--title …] | reset | close --session S
pulse datalabs run --path P.ipynb [--params '{"k": "v"}'] [--output P2.ipynb]
pulse datalabs read --path P.ipynb [--cells 2-7] [--outputs false]
pulse datalabs export --path P.ipynb --to html|pdf|py|md [--no_input true] [--output …]
pulse datalabs report --path P.ipynb [--params …] [--to ПАПКА] [--format pdf] [--code true] [--notify false]
pulse datalabs check
pulse datalabs guest create --login L --root ПАПКА [--days 7] [--note …] [--reset true] | guest list | guest revoke --login L
```

Правила для агентов — `skills/datalabs.md`.

## Разработка

```bash
pip install -r backend/requirements-dev.txt
pulse-plugin check
cd backend && python -m pytest          # без Jupyter и Docker
```

Проверка на живом Jupyter — образ (`docker build`) и `docker run` с `PULSE_PLUGIN_FS_DIR`, см. `CHANGELOG.md`.
Нужен Пульс с контрактом плагинов 1.11.
