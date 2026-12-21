# Архитектура Monino Tools

## Репозитории и зоны ответственности

Monino Tools состоит из четырёх репозиториев:

| Репозиторий | Ответственность |
| --- | --- |
| `monino-tools-api` | API, схема данных, миграции и работа с изображениями |
| `monino-tools-admin` | Интерфейс администратора |
| `monino-tools-user` | Публичный каталог и точка запуска production workflow |
| `monino-tools-nginx` | Compose, nginx, backup, deploy, rollback и состав production-релиза |

Корневой репозиторий подключает API, admin и user как Git submodule. Каждый его
коммит поэтому указывает на точный commit каждого приложения. Production никогда
не обновляет submodule через `--remote`: workflow получает уже зафиксированное дерево
из неизменяемого корневого тега.

## Два уровня версий

### Версия приложения

API, admin и user версионируются независимо по SemVer. В каждом репозитории версия
хранится в `package.json` и `package-lock.json`, а выпущенная версия закрепляется:

- тегом `vMAJOR.MINOR.PATCH`;
- GitHub Release;
- записью в `CHANGELOG.md`;
- точным commit SHA.

Одинаковый номер тега в разных репозиториях не означает один общий релиз. Например,
`api/v1.2.0` и `user/v1.2.0` являются независимыми версиями разных приложений.

### Состав production-релиза

Совместимая комбинация приложений фиксируется в корневом `release.env`:

```dotenv
RELEASE_VERSION=YYYY.MM.DD.N
INFRA_VERSION=MAJOR.MINOR.PATCH
API_VERSION=MAJOR.MINOR.PATCH
API_COMMIT=<40-character SHA>
ADMIN_VERSION=MAJOR.MINOR.PATCH
ADMIN_COMMIT=<40-character SHA>
USER_VERSION=MAJOR.MINOR.PATCH
USER_COMMIT=<40-character SHA>
```

`RELEASE_VERSION` — CalVer-идентификатор конкретного развёртывания. Он отличает
несколько production-комбинаций, созданных в один день. `INFRA_VERSION` — SemVer
корневого репозитория и его неизменяемого тега. Версии приложений и SHA определяют,
какие именно исходники входят в эту комбинацию.

Таким образом, новый тег приложения только делает версию доступной для релиза.
Production изменяется лишь после обновления `release.env`, проверки и deployment
корневого тега.

## Выпуск версии приложения

```mermaid
flowchart LR
    A[Conventional commits] --> B[CI приложения]
    B --> C[Release Please]
    C --> D[Release PR]
    D --> E[package.json и package-lock.json]
    D --> F[CHANGELOG.md]
    D --> G[Release manifest приложения]
    E --> H[Merge release PR]
    F --> H
    G --> H
    H --> I[Тег vX.Y.Z]
    I --> J[GitHub Release]
```

Новые commit-сообщения проверяются в CI. Основные правила:

- `fix:` увеличивает patch;
- `feat:` увеличивает minor;
- `type!:` или `BREAKING CHANGE:` увеличивает major;
- `docs:`, `refactor:`, `perf:`, `build:`, `ci:`, `test:`, `style:`, `chore:` и
  `ops:` описывают остальные изменения.

Release Please создаёт и поддерживает release PR. Слияние этого PR обновляет
версию пакета и changelog, затем создаёт тег и GitHub Release. Теги вручную для
обычного выпуска приложения не создаются.

## Подготовка production-релиза

Для новой production-комбинации:

1. Выбираются уже выпущенные версии API, admin и user.
2. Submodule корневого репозитория переключаются на commits этих версий.
3. В `release.env` записываются их SemVer и полные SHA.
4. `RELEASE_VERSION` получает следующий CalVer-номер.
5. `INFRA_VERSION` увеличивается, чтобы создать новый неизменяемый корневой тег.
6. `validate-release.sh` проверяет `VERSION`, `release.env`, версии пакетов и SHA
   submodule.
7. Корневой CI проверяет shell-скрипты, Compose, production-образы, backup/restore
   и очистку изображений.
8. После успешного CI создаётся корневой тег `v<INFRA_VERSION>`.

Корневой тег определяет вход CI. На хост передаётся проверенный по SHA-256
комплект из этого коммита. В комплекте нет Git, исходных деревьев и рабочего env.

## Production workflow

Действующий механизм на Джино сохраняется до отдельного перехода. Предложенный
workflow в user сериализует ручные операции и оба прежних расписания.
Сборка и публикация находятся в корневом CI. Образы приложений задаются по
digest, локальный режим сборки вынесен в docker-compose.dev.yml.

Контроллер проверяет OCI, состав файлов, версии, API, миграции и схему
PostgreSQL. Верификация выполняется в изолированном проекте. Перед заменой
создаётся проверяемая копия действующего комплекта данных. Меняются только
приложения с другой конфигурацией или образом. Прокси, ACME, pgAdmin, БД и
их точки монтирования остаются на месте. Одна атомарная замена ссылки
выбирает поколение с current и previous. Возврат использует полный комплект,
сохраняя текущие данные. Подробности и ограничения в
[инструкции](DEPLOYMENT.md) и [отчёте I2](docs/i2-release.md).
