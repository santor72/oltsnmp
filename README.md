# OLT FastAPI Service
Идея заимствована из https://github.com/Cepat-Kilat-Teknologi/snmp-olt-zte
Python/FastAPI сервис для опроса OLT и ONU. Исходно был сделан как перенос логики из Cepat-Kilat-Teknologi/snmp-olt-zte `GetByBoardIDPonIDAndOnuID`, `GetByBoardIDAndPonID` и оптимизированного варианта `GetByBoardIDAndPonIDNew`, затем был расширен CLI-опросом, кешем, auto-detect vendor и vendor/inventory архитектурой.

Сейчас сервис умеет:
- получать детальную информацию по одной ONU по SNMP;
- получать детальную информацию по ONU по SNMP через port-формат `gpon-olt_1/1/1`;
- получать список ONU на PON двумя способами: `onus` и `onus-new`;
- получать данные по CLI через SSH или Telnet;
- делать fallback на CLI в `/onu`, если SNMP вернул timeout;
- кешировать ответы в Redis;
- определять vendor по явному параметру, через NetBox, Zabbix или SNMP `sysObjectID`.

## Endpoints

- `GET /health`
- `GET /onu`
- `GET /onup`
- `GET /onudebug`
- `GET /ports`
- `GET /onus`
- `GET /onus-new`
- `GET /onucli`
- `DELETE /cache/invalidate`
- `DELETE /cache/clear`

### `/onu`

Получение подробной информации по одной ONU.

Пример:

```bash
curl "http://127.0.0.1:8000/onu?olt_ip=10.5.0.21&board_id=1&pon_id=1&onu_id=125"
```

Параметры:
- `olt_ip` обязательный
- `board_id` обязательный
- `pon_id` обязательный
- `onu_id` обязательный
- `vendor` необязательный, явный override vendor
- `nocache` необязательный, `true` пропускает чтение из кеша и обновляет его после запроса
- `debug` необязательный, включает debug headers по vendor resolution

Особенность:
- если SNMP на первом запросе имени ONU вернул timeout, сервис пытается получить данные через CLI fallback;
- для ZTE fallback transport по умолчанию: `telnet`.

### `/onup`

Получение подробной информации по одной ONU через port-строку.

Пример:

```bash
curl "http://127.0.0.1:8000/onup?olt_ip=10.5.0.21&port=gpon-olt_1/1/1&onu_id=125"
```

Параметры:
- `olt_ip` обязательный
- `port` обязательный, формат `gpon-olt_<shelf>/<slot>/<port>` или bare `1/1/1`
- `onu_id` обязательный
- `vendor` необязательный, явный override vendor
- `nocache` необязательный, `true` пропускает чтение из кеша и обновляет его после запроса
- `debug` необязательный, включает debug headers по vendor resolution

Особенность:
- `port` разбирается внутри ZTE adapter;
- для ZTE SNMP OID индекс считается через байты: `type/shelf/slot/port`;
- `type` сейчас сохраняется в port-строке как резерв для будущих vendor-variants.
- если префикс не передан, ZTE использует default `gpon-olt`.

В ответе `/onup` поле `last_offline` сохраняет прежний формат и значение.
`last_offline_at` содержит время отключения по RFC 3339 со смещением UTC или
`null`. Пример для `gpon-olt_1/2/9`, ONU 70:

```json
{
  "last_offline": "2026-11-30 23:04:51",
  "last_offline_at": "2026-11-30T23:04:51+03:00"
}
```

Это событие произошло в `20:04:51Z`. Для SNMP `DateAndTime` из 11 байтов
смещение берётся из события. Для 8 байтов и при CLI fallback используются
настройки часов этого ZTE OLT, прочитанные по SNMP. Название зоны (например,
`MSK`) используется как справочная метка.

Настройки кешируются в Redis по IP OLT на 5 минут, включая запросы с
`nocache=true`, который обновляет ответ ONU. Без Redis настройки читаются
напрямую. На получение настроек отводится до 1,5 секунды.

Каждый успешный ответ `/onup` содержит HTTP-заголовок `X-Observed-At`,
например `2026-11-30T20:05:33Z`. Это время по часам сервера oltsnmp в UTC
после завершения SNMP-опроса или успешного CLI fallback. Redis хранит
результат и метку одним объектом с общим TTL. Ответ из кеша возвращает метку
исходного опроса. Запись без метки вызывает новый опрос, как и
`nocache=true`. Если новый опрос завершится ошибкой, ответ будет без
заголовка, а предыдущая успешная запись сохранится до истечения TTL.

Историческое локальное время вычисляется в предположении, что прочитанные
настройки действовали в дату события. При обнаружении изменения настроек
новые опросы возвращают `null` за период, для которого смещение установить
нельзя. Уже сохранённый ответ ONU обновляется по своему TTL. Состояние
наблюдения за сменой настроек хранится в Redis и сбрасывается при очистке
всего кеша. При нулевой или неизвестной дате, недоступных настройках,
одноразовых сезонных правилах и в неоднозначных окрестностях сезонных
переходов новое поле равно `null`. Для повторяющихся правил вблизи перехода
учитывается неопределённость формата ZTE: MIB не уточняет, указана граница
времени до перевода часов или после.

Интеграция NetBox передаёт `last_offline` из oltsnmp как `last_offline_raw`,
а `last_offline_at` передаёт клиенту напрямую, включая `null`.
Значение `observed_at` публикуется из заголовка `X-Observed-At`.

### `/onudebug`

Диагностический маршрут для проверки того же порта и ONU.
Поле `onu` использует общую модель `ONUCustomerInfo`.

Возвращает:
- обычные данные ONU из `/onup`;
- список `field -> oid` для всех SNMP-полей, которые читает `/onup`;
- raw вывод CLI-команд для ZTE:
  - `sh gpon onu detail-info gpon-onu_<port>:<onu_id>`
  - `sh pon power attenuation gpon-onu_<port>:<onu_id>`

Пример:

```bash
curl "http://127.0.0.1:8000/onudebug?olt_ip=10.5.0.21&port=1/2/10&onu_id=46"
```

Это удобно, когда нужно сравнить:
- какой SNMP OID был построен;
- что в ответ вернул SNMP;
- что при этом видит CLI.

### `/ports`

`GET /ports?olt_ip=192.0.2.10&nocache=false` возвращает объект с
`observed_at` (время завершения SNMP-опроса в UTC) и массивом `ports`.
Профиль `zte320` для каждого `ifIndex` берёт имя физического PON-порта
из `IF-MIB::ifName`, а если подходящего имени там нет — из `IF-MIB::ifDescr`.
Имена вида `gpon_1/1/1` и `epon_1/1/1` приводятся к формату с `-olt_`.
Профиль `zte300` читает `IF-MIB::ifName` и преобразует `gpon_1/1/1`
в `gpon-olt_1/1/1`. Оба профиля возвращают порты без ONU, сортируют их
по полке, слоту и порту и передают SNMP-индекс в `ifindex`.
Передавайте полученный `id` как `port` в `/onus-new` и `/onup`.

Для C300 укажите `vendor=zte300` в каждом запросе. Для текущего профиля
используйте `vendor=zte320`. Значения `zte` и `zteolt-2.1` выбирают
`zte320`. Кеш ответов использует каноническое имя профиля.

Кеш хранит ответ целиком с TTL `CACHE_TTL_ONUS_NEW`.
`nocache=true` пропускает чтение кеша и сохраняет результат успешного опроса.
Успешный опрос без PON-портов возвращает `ports: []`, таймаут SNMP — HTTP 504.
Поддерживаются параметры `vendor` и `debug`.

### `/onus`

Получение списка ONU на PON. После walk по именам делает batched `get_many` по 4 OID на каждую ONU.

Пример:

```bash
curl "http://127.0.0.1:8000/onus?olt_ip=10.5.0.21&port=gpon-olt_1/1/1"
```

### `/onus-new`

Получение списка ONU на PON через несколько table walk и merge результатов в памяти.

Успешный ответ содержит массив ONU, включая `[]` для пустого списка, и
заголовок `X-Observed-At` со временем завершения опроса в UTC. Redis хранит
список и метку с общим TTL `CACHE_TTL_ONUS_NEW`. При попадании в кеш
возвращается исходная метка. Старый кеш без метки и `nocache=true`
запускают новый опрос. При ошибке опроса прежняя запись сохраняется,
а ответ с ошибкой возвращается без заголовка.

Пример:

```bash
curl "http://127.0.0.1:8000/onus-new?olt_ip=10.5.0.21&port=gpon-olt_1/1/1"
```

Разница с `/onus`:
- `/onus` делает `1 walk + 4 get на ONU`;
- `/onus-new` делает несколько `walk` по таблицам и затем склеивает данные.

Это нужно для сравнения производительности и поведения на реальных OLT.

### `/onucli`

CLI-опрос по одной ONU.

Пример:

```bash
curl "http://127.0.0.1:8000/onucli?olt_ip=10.5.0.21&port=gpon-olt_1/1/1&onu_id=125&access=telnet"
```

Параметры:
- `olt_ip`, `port` и `onu_id` обязательные
- `access` со значениями `ssh` или `telnet`

Для ZTE CLI внутри адаптера используется интерфейс вида `gpon-onu_<shelf>/<slot>/<port>:<onu>`.

### `/cache/invalidate`

Удаляет ключи кеша для конкретного OLT/PON и, при наличии `onu_id`, также для одной ONU.

Примеры:

```bash
curl -X DELETE "http://127.0.0.1:8000/cache/invalidate?olt_ip=10.5.0.21&board_id=1&pon_id=1"
curl -X DELETE "http://127.0.0.1:8000/cache/invalidate?olt_ip=10.5.0.21&board_id=1&pon_id=1&onu_id=125"
curl -X DELETE "http://127.0.0.1:8000/cache/invalidate?olt_ip=10.5.0.21&port=gpon-olt_1/1/1"
curl -X DELETE "http://127.0.0.1:8000/cache/invalidate?olt_ip=10.5.0.21&port=gpon-olt_1/1/1&onu_id=125"
```

### `/cache/clear`

Полностью очищает кеш по префиксу `REDIS_PREFIX`.

```bash
curl -X DELETE "http://127.0.0.1:8000/cache/clear"
```

## Vendor Resolution

Если `vendor` не передан явно, используется следующая цепочка:

1. `NetBoxInventory`
2. `ZabbixInventory`
3. `SNMPPlatformInventory`
4. `DEFAULT_VENDOR`

### 1. NetBoxInventory

Если заданы `NETBOX_URL` и `NETBOX_TOKEN`, сервис ищет `olt_ip` в IPAM NetBox и находит устройство по привязке IP к его интерфейсу. Производитель из `device_type.manufacturer` сопоставляется с `VendorRegistry` по slug или имени. Модель из `device_type.model` доступна в поле `olt_model` заголовка `X-Vendor-Debug` при успешном выборе адаптера через NetBox и `debug=true`.

При отсутствии совпадения, нескольких устройствах с одним IP, неподдерживаемом производителе, ошибке API или таймауте поиск продолжается в Zabbix. Токену нужны права на чтение IP-адресов и устройств.

### 2. ZabbixInventory

Если заданы `ZABBIX_URL` и `ZABBIX_TOKEN`, сервис:
- ищет хост по `olt_ip` через `hostinterface.get`;
- собирает уникальные `hostid`;
- если найден ровно один хост, читает `tags` и `inheritedTags`;
- ищет тег `vendor`;
- прогоняет значение через `VendorRegistry`.

### 3. SNMPPlatformInventory

Если NetBox и Zabbix не дали результата:
- сервис опрашивает `.1.3.6.1.2.1.1.2.0`;
- получает `sysObjectID`;
- ищет его в `data/platforms.csv`;
- если строка найдена, сначала пробует определить vendor по `full_name`, затем по `vendor`;
- значения из CSV нормализуются в lower case.

### 4. DEFAULT_VENDOR

Если inventory ничего не нашел, используется `DEFAULT_VENDOR`.

## Debug Headers

Если передать `debug=true`, сервис вернет заголовки:
- `X-Vendor-Debug`
- `X-Resolved-Vendor`
- `X-Vendor-Source`

Пример:

```bash
curl -i "http://127.0.0.1:8000/onu?olt_ip=10.5.0.21&board_id=1&pon_id=1&onu_id=125&debug=true"
```

`X-Vendor-Debug` содержит JSON с деталями резолва, например:

```json
{"requested_vendor":null,"resolved_vendor":"zte","source":"zabbix","zabbix_enabled":true,"zabbix_host_count":1,"zabbix_vendor_tag":"zte","inventory_lookup_value":"zte","inventory_oid":null,"note":"vendor tag found in zabbix host tags"}
```

## CLI Polling

CLI реализован только внутри vendor adapter для ZTE.

Команды:
- `show pon onu information gpon-onu_1/<board>/<pon>:<onu>`
- `show pon power olt-rx gpon-onu_1/<board>/<pon>:<onu>`
- `show pon power onu-rx gpon-onu_1/<board>/<pon>:<onu>`
- `show gpon onu state gpon-olt_1/<board>/<pon> <onu>`
- `show gpon remote-onu interface eth gpon-onu_1/<board>/<pon>:<onu>`
- `show gpon remote-onu model gpon-onu_1/<board>/<pon>:<onu>`

Парсинг делается через TextFSM шаблоны в `app/vendors/zte/textfsm_templates/`.

## Cache

Если `REDIS_HOST` задан, сервис кеширует:
- `/onu`
- `/onup`
- `/onudebug`
- `/onus`
- `/onus-new`
- `/onucli`

Особенности:
- при недоступном Redis сервис не падает, просто работает без кеша;
- `nocache=true` отключает чтение из кеша, но после успешного запроса значение все равно перезаписывается в кеш;
- ключи включают vendor, а для `/onucli` еще и тип доступа;
- для `/onup`, `/onudebug`, `/onus`, `/onus-new` и `/onucli` ключ включает `port`;
- `/onup` и `/onus-new` хранят `data` и `observed_at` в одном JSON-объекте с общим TTL.

## Environment Variables

- `SNMP_COMMUNITY` — обязательна для SNMP-опроса через окружение

Основные:
- `SNMP_PORT=161`
- `SNMP_TIMEOUT=2`
- `SNMP_RETRIES=1`
- `OLT_TIMEZONE=Asia/Jakarta`
- `DEFAULT_VENDOR=zte`

CLI:
- `CLI_USERNAME`
- `CLI_PASSWORD`
- `CLI_SECRET`
- `CLI_SSH_PORT=22`
- `CLI_TELNET_PORT=23`
- `CLI_TIMEOUT=10`

Redis:
- `REDIS_HOST`
- `REDIS_PORT=6379`
- `REDIS_PASSWORD`
- `REDIS_DB=0`
- `REDIS_PREFIX=zte-olt-fastapi`
- `CACHE_TTL_ONU=60`
- `CACHE_TTL_ONUS=300`
- `CACHE_TTL_ONUS_NEW=300`
- `CACHE_TTL_ONUCLI=60`

NetBox:
- `NETBOX_URL` — базовый URL NetBox, например `https://netbox.example.org`
- `NETBOX_TOKEN` — API-токен NetBox v1 или v2
- `NETBOX_TIMEOUT=5` — лимит времени на поиск устройства и на каждый отдельный этап чтения профиля в секундах
- `NETBOX_SECRETS_ENABLED=0` — выставьте `1`, чтобы включить профили доступа OLT
- `NETBOX_SECRETS_PRIVATE_KEY_FILE` — путь к приватному PEM-ключу сервисной учётной записи

Zabbix:
- `ZABBIX_URL`
- `ZABBIX_TOKEN`
- `ZABBIX_TIMEOUT=5`

Debug:
- `DEBUG=0`

Полный пример есть в `.env.example`.

## Профили доступа OLT в NetBox

1. В настройке `PLUGINS_CONFIG["netbox_secrets"]["apps"]` добавьте `extras.tag` к существующим типам объектов.
2. Создайте роли с точными slug `snmp_ro`, `snmp_rw`, `cli_login`, `cli_password`, `cli_enable`. Для опроса требуется `snmp_ro`. Для CLI требуются `cli_login` и `cli_password`. Запись `cli_enable` нужна только для групп, использующих `enable()`. Роль `snmp_rw` зарезервирована для будущих операций записи.
3. Создайте тег с непустым slug вида `secrets-<имя>` для каждой группы. При создании секрета выберите тег в качестве **Assigned object** с типом `extras.tag`. На одну роль допускается одна запись на тег. Назначьте OLT один тег профиля.
4. Для сервисной учётной записи настройте API-токен с доступом на чтение IPAM, устройств, тегов и нужных секретов. Активируйте её пользовательский ключ в плагине. Задайте `NETBOX_URL`, `NETBOX_TOKEN`, `NETBOX_SECRETS_ENABLED=1` и `NETBOX_SECRETS_PRIVATE_KEY_FILE`. В контейнере путь указывает на PEM-файл, смонтированный для чтения. Для Compose можно добавить в `app.volumes` запись вида `/secure/olt-netbox.pem:/run/secrets/olt-netbox.pem:ro`.

Для зарегистрированного OLT сервис выбирает его тег профиля. При отсутствии тега используется `secrets-default`, если он создан в NetBox. При отсутствии обоих тегов, при неизвестном IP или отключённой интеграции, включая отсутствие URL или токена, используется окружение. Неоднозначный IP, несколько тегов профиля, ошибки NetBox и отсутствующий обязательный секрет приводят к ошибке соответствующего опроса.

SNMP и CLI используют один профиль в пределах запроса. Следующий фактический опрос получает актуальные секреты. При проверке ротации используйте `nocache=true`, чтобы обновить кеш ответа.

Для пилота назначьте теги по одному OLT из каждой группы, проверьте SNMP и CLI, затем проверьте зарегистрированный OLT без тега и IP вне NetBox. Создание `secrets-default` распространяет профиль на все зарегистрированные OLT без собственного тега. [API netbox-secrets](https://github.com/Onemind-Services-LLC/netbox-secrets/blob/v3.2.0/docs/api.md)

## Local Run

```bash
cd python_fastapi
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
PYTHONPATH=. uvicorn app.main:app --reload
```

Для опроса через окружение задайте `SNMP_COMMUNITY`. При использовании профилей NetBox настройте интеграцию ниже.

## Docker

```bash
cd python_fastapi
cp .env.example .env
docker compose up --build
```

В образ копируются:
- `app/`
- `data/`
- `requirements.txt`

### Доступ из контейнера к localhost хоста

В контейнере `localhost` указывает на сам контейнер, а не на хост-машину.

Для Docker Desktop обычно можно использовать:

```env
ZABBIX_URL=http://host.docker.internal/zabbix/api_jsonrpc.php
```

Если нужен Linux-хост, удобно добавить `extra_hosts` в compose:

```yaml
extra_hosts:
  - "host.docker.internal:host-gateway"
```

## Project Structure

```text
python_fastapi/
  app/
    core/
      provider.py
      registry.py
      vendor_resolver.py
    inventory/
      chain.py
      provider.py
      snmp_platform.py
      zabbix.py
      netbox.py
    services/
      onu_service.py
    vendors/zte/
      adapter.py
      clock.py
      cli_parser.py
      cli_transport.py
      oid.py
      textfsm_templates/
    cache.py
    config.py
    main.py
    models.py
    snmp_client.py
    transformers.py
  data/
    platforms.csv
  tests/
  Dockerfile
  docker-compose.yaml
  requirements.txt
```

## Architecture

### API Layer

`app/main.py`

Отвечает за:
- FastAPI routes;
- построение зависимостей;
- применение кеша;
- фиксацию серверного времени завершения опроса для `X-Observed-At` в `/onup` и `/onus-new`;
- выдачу debug headers;
- конвертацию ошибок в HTTP status codes.

### Service Layer

`app/services/onu_service.py`

Отвечает за:
- работу через `VendorRegistry`;
- fallback на CLI при SNMP timeout в `/onu` и `/onup`.
  Для `/onup` сервис вызывает `VendorProvider.get_onup_cli_fallback()`.

### Vendor Layer

Сейчас реализован только `ZTEAdapter`.

Отвечает за:
- ZTE OID mapping;
- ZTE CLI transport;
- ZTE CLI parsing;
- декодирование времени события и разрешение смещения по настройкам OLT в `clock.py`;
- преобразование сырых SNMP/CLI значений в API модели.

### Inventory Layer

Отвечает за auto-detect vendor.

Сейчас есть:
- `NetBoxInventory`
- `ZabbixInventory`
- `SNMPPlatformInventory`
- `InventoryChain`

### Core Layer

- `VendorProvider` задает контракт vendor adapter;
- `VendorRegistry` сопоставляет `vendor_tags` с адаптером;
- `VendorResolver` оркестрирует выбор vendor.

## Extending the Project

### Добавить нового vendor

1. Создать новый adapter по контракту `VendorProvider`.
2. Добавить `vendor_tags`.
3. Реализовать SNMP и, при необходимости, CLI transport/parser внутри vendor-модуля.
4. Для `get_onup()` и успешного `get_onup_cli_fallback()` возвращать `ONUPortInfo`.
   Заполнять `last_offline_at` по правилам оборудования или возвращать `null`.
   Серверную метку `X-Observed-At` формирует общий маршрут.
5. Подключить adapter в `main.py` через `VendorRegistry`. При необходимости дополнить `platforms.csv`.
6. Проверить время события на примерах SNMP и CLI, включая отсутствующую
   дату или неизвестное смещение.

Подробности для разработчиков приведены в [контракте времени для /onup](AGENTS.md#контракт-времени-для-onup).

### Добавить новый inventory provider

1. Реализовать `lookup_vendor(olt_ip) -> InventoryLookupResult`.
2. Добавить provider в `InventoryChain` в нужном порядке.
3. Добавить тесты.

## Tests

```bash
cd python_fastapi
PYTHONPATH=. python3 -m unittest discover -s tests -v
python3 -m py_compile app/core/*.py app/services/*.py app/vendors/zte/*.py app/inventory/*.py app/*.py tests/*.py
```

Тестами покрыты:
- OID генерация;
- преобразование значений;
- сервисный слой;
- TextFSM parser;
- `VendorResolver`;
- `NetBoxInventory`;
- `ZabbixInventory`;
- `SNMPPlatformInventory`;
- `InventoryChain`.

## Dependencies

- `fastapi`
- `uvicorn`
- `pysnmp`
- `netmiko`
- `textfsm`
- `redis`
- `zabbix-utils`
- `httpx`

## Current Limitations

- Сейчас реализован только один vendor adapter: ZTE.
- `SNMPPlatformInventory` зависит от качества `data/platforms.csv`.
- `/onu` fallback на CLI включен только для timeout, а не для всех SNMP ошибок.
- Для CLI используются ZTE-specific команды и шаблоны.

## Notes

- `/onu` использует `board_id + pon_id`; новые port-based endpoints используют `port` вида `gpon-olt_<shelf>/<slot>/<port>` или `<shelf>/<slot>/<port>`.
- `onu` и `onucli` возвращают согласованную верхнеуровневую структуру, но `onucli` всегда содержит `cli_details`, а `onu` содержит их только при fallback.
- В debug-логах полезно различать количество интерфейсов Zabbix и количество уникальных `hostid`: для выбора vendor используется именно уникальный хост.
