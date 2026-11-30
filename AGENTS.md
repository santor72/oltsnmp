# AGENTS.md

Этот файл нужен как рабочая памятка для дальнейшей разработки `python_fastapi`.

## Goal

Сервис опрашивает OLT/ONU и выдает HTTP API. Архитектура уже подготовлена не только под ZTE, но и под дальнейшее добавление других вендоров и inventory sources.

Текущий приоритет архитектуры:
- не смешивать FastAPI route-логику с vendor-specific кодом;
- держать SNMP/CLI/Inventory по разным слоям;
- расширять проект через адаптеры и провайдеры, а не через `if vendor == ...` по всему коду.

## Current State

Сейчас реализовано:
- vendor adapter: только `ZTEAdapter`
- inventory providers:
  - `NetBoxInventory`
  - `ZabbixInventory`
  - `SNMPPlatformInventory`
  - `InventoryChain`
- сервисные endpoints:
  - `/onu`
  - `/onup`
  - `/onudebug`
  - `/onus`
  - `/onus-new`
  - `/onucli`
  - `/cache/invalidate`
  - `/cache/clear`
- Redis cache
- CLI fallback из `/onu` и `/onup` при SNMP timeout
- `last_offline_at` в JSON `/onup` и заголовок `X-Observed-At` в ответах `/onup` и `/onus-new`
- Debug headers по vendor resolution

## Important Architectural Rules

### 1. Vendor-specific код должен жить внутри vendor module

Не выносить наружу:
- SNMP OID формулы конкретного вендора
- CLI команды конкретного вендора
- TextFSM шаблоны конкретного вендора
- семантику времени событий и чтение настроек часов OLT
- device_type для `netmiko`
- vendor-specific transport defaults

Сейчас все это для ZTE должно жить в:
- `app/vendors/zte/adapter.py`
- `app/vendors/zte/clock.py`
- `app/vendors/zte/oid.py`
- `app/vendors/zte/cli_transport.py`
- `app/vendors/zte/cli_parser.py`
- `app/vendors/zte/textfsm_templates/`

### 2. API слой не должен знать детали vendor detection

`app/main.py` должен только:
- собрать зависимости;
- вызвать `VendorResolver`;
- работать с кешем;
- фиксировать время завершения опроса для `X-Observed-At`;
- вернуть HTTP response.

Нельзя снова тащить в routes:
- прямой вызов Zabbix API;
- прямой вызов SNMP `sysObjectID`;
- разбор `platforms.csv`.

### 3. VendorResolver должен оставаться тонким

Его задача:
- explicit vendor override;
- inventory lookup;
- fallback to default vendor.

Он не должен содержать тяжелую бизнес-логику конкретного inventory source.

### 4. Inventory должен расширяться через provider chain

Новые источники определения vendor нужно добавлять как отдельные провайдеры, а не переписывать `VendorResolver`.

Текущий контракт:
- `InventoryProvider.lookup_vendor(olt_ip) -> InventoryLookupResult`

## Current File Map

### API and app wiring

- `app/main.py`
- `app/config.py`
- `app/models.py`
- `app/cache.py`

### Core

- `app/core/provider.py`
- `app/core/registry.py`
- `app/core/vendor_resolver.py`

### Service layer

- `app/services/onu_service.py`

### Inventory layer

- `app/inventory/provider.py`
- `app/inventory/chain.py`
- `app/inventory/netbox.py`
- `app/inventory/zabbix.py`
- `app/inventory/snmp_platform.py`

### Vendor layer

- `app/vendors/zte/adapter.py`
- `app/vendors/zte/clock.py`
- `app/vendors/zte/oid.py`
- `app/vendors/zte/cli_transport.py`
- `app/vendors/zte/cli_parser.py`
- `app/vendors/zte/textfsm_templates/*`

### Data

- `data/platforms.csv`

### Tests

- `tests/test_service.py`
- `tests/test_onup_event_time.py`
- `tests/test_oid.py`
- `tests/test_cli_parser.py`
- `tests/test_vendor_resolver.py`
- `tests/test_netbox_inventory.py`
- `tests/test_zabbix_inventory.py`
- `tests/test_snmp_platform_inventory.py`
- `tests/test_inventory_chain.py`
- `tests/test_transformers.py`

## How Vendor Resolution Works

Если `vendor` передан явно в query:
- он идет в `VendorRegistry`
- inventory пропускается

Если `vendor` не передан:
- `VendorResolver` вызывает `InventoryChain`
- порядок сейчас такой:
  1. `NetBoxInventory` (при наличии `NETBOX_URL` и `NETBOX_TOKEN`)
  2. `ZabbixInventory` (при наличии `ZABBIX_URL` и `ZABBIX_TOKEN`)
  3. `SNMPPlatformInventory`
- если ни один провайдер не дал match:
  - используется `DEFAULT_VENDOR`

Debug информация уходит в response headers:
- `X-Vendor-Debug`
- `X-Resolved-Vendor`
- `X-Vendor-Source`

А при `DEBUG=1` также пишется в container logs.

## How NetBox Inventory Works

`NetBoxInventory` ищет IP OLT в IPAM и следует привязке адреса к интерфейсу устройства. Если найдено ровно одно устройство, производитель из `device_type.manufacturer` сопоставляется с `VendorRegistry`. При успешном матче `device_type.model` доступен в `X-Vendor-Debug` как `olt_model`.

`NETBOX_TIMEOUT` задаёт общий лимит времени поиска. При отсутствии матча, неоднозначном IP, ошибке API или таймауте `InventoryChain` пробует следующий источник.

## How Zabbix Inventory Works

`ZabbixInventory`:
- использует `zabbix-utils`
- делает lookup по `hostinterface.get(filter={"ip": olt_ip})`
- затем `host.get(... selectTags="extend", selectInheritedTags="extend")`
- ищет tag `vendor`
- прогоняет найденное значение через `VendorRegistry`

Важно:
- для решения используется число уникальных `hostid`, а не количество интерфейсов;
- timeout настраивается через `ZABBIX_TIMEOUT`;
- если пакет `zabbix-utils` отсутствует, lookup вернет miss с note об ошибке.

## How SNMP Platform Inventory Works

`SNMPPlatformInventory`:
- опрашивает `.1.3.6.1.2.1.1.2.0`
- нормализует `sysObjectID`
- ищет его в `data/platforms.csv`
- сначала пытается резолвить vendor через `full_name.lower()`
- если не получилось, через `vendor.lower()`

Важно:
- `platforms.csv` должен попадать в Docker image;
- `Dockerfile` уже копирует `data/`;
- если CSV структура изменится, придется обновить `_load_platforms`.

## How ZTE Adapter Works

### SNMP detail

`ZTEAdapter.get_onu()`:
- сначала делает direct `get` по name OID;
- если timeout, исключение уходит в сервисный слой, где может сработать CLI fallback;
- затем отдельными `get` собирает detail-поля.

### List mode 1

`ZTEAdapter.get_onus()`:
- `walk` по именам ONU;
- затем `get_many` по 4 OID на каждую ONU.

### List mode 2

`ZTEAdapter.get_onus_new()`:
- несколько `walk` по разным таблицам;
- merge по `onu_id`.

### CLI mode

`ZTEAdapter.get_onu_cli()`:
- собирает ZTE-specific команды;
- вызывает `ZTECLITransport`;
- парсит ответы через TextFSM.

### Время отключения в ZTE

`ZTEAdapter.get_onup()` передаёт в `ZTEClock` время из сырых байтов SNMP.
`get_onup_cli_fallback()` использует тот же расчёт для времени из истории CLI.
Для 11-байтового `DateAndTime` используется смещение из события. Для
8-байтовой даты и локального времени из CLI смещение определяется по
настройкам часов конкретного OLT. Допущение об исторической применимости
текущих настроек и ограничения сезонных правил описаны в [README](README.md#onup).

## Контракт времени для /onup

| Значение | Источник и ответственность |
|---|---|
| `last_offline` в JSON | Адаптер сохраняет прежний формат и значение поля. |
| `last_offline_at` в JSON | Адаптер возвращает время отключения в RFC 3339 со смещением UTC либо `null`. |
| `X-Observed-At` в заголовке | API фиксирует по часам сервера время завершения успешного сбора, в UTC до секунды с суффиксом `Z`. |

`VendorProvider.get_onup()` и `VendorProvider.get_onup_cli_fallback()`
возвращают `ONUPortInfo`. Сервис вызывает метод fallback при таймауте
основного SNMP-опроса. Прямой вызов `/onucli` использует `get_onup_cli()`
и возвращает `ONUCLIInfo`. Заголовок присутствует в успешных ответах
`/onup` и `/onus-new` независимо от `debug`. Тело `/onus-new`
остаётся массивом `ONUInfoPerBoard`, в том числе при пустом списке.

Для нового адаптера определяйте семантику сырого времени по MIB или
документации оборудования для конкретного семейства и прошивки. Используйте
встроенное в событие смещение, если формат его содержит. Для локального
времени применяйте настройки OLT, подходящие для даты события. При нулевой,
невалидной или неоднозначной дате, недоступных настройках или известной смене
зоны без истории возвращайте `last_offline_at: null` вместе с остальными
данными ONU. Ошибка чтения вспомогательных настроек часов обрабатывается
внутри адаптера как недоступное смещение. Определяйте смещение по данным
оборудования конкретного вендора. `OLT_TIMEZONE` используется в прежнем
расчёте uptime.

API формирует `X-Observed-At` после возврата результата сервиса, включая
успешный CLI fallback, и до записи в Redis. При попадании в кеш используется
сохранённая метка опроса. Для NetBox эта метка становится полем
`observed_at`, исходный `last_offline` становится `last_offline_raw`,
а `last_offline_at` передаётся как есть, включая `null`.

## How CLI Works

`ZTECLITransport`:
- работает через `netmiko`
- поддерживает `ssh` и `telnet`
- device types зашиты внутри vendor transport:
  - `zte_zxros`
  - `zte_zxros_telnet`

Это правильно и не должно снова возвращаться в общий слой.

## Cache Rules

Redis cache keys включают:
- endpoint type
- vendor
- `olt_ip`
- `board_id` и `pon_id` или `port`, в зависимости от endpoint
- `onu_id`, если применимо
- `access` для `/onucli`

Параметр `nocache=true`:
- пропускает чтение из кеша;
- обновляет кеш ответа после успешного опроса.

Записи `/onup` и `/onus-new` содержат `data` (тело ответа) и
`observed_at` (метку) в одном JSON-объекте. Сохраняйте его одним Redis
`SET` с TTL маршрута (`CACHE_TTL_ONU` или `CACHE_TTL_ONUS_NEW`),
чтобы параллельные опросы сохраняли согласованные пары.
Старая запись без метки считается промахом. При ошибке опроса сохраняется
предыдущая успешная запись, а ответ с ошибкой уходит без `X-Observed-At`.

Настройки часов ZTE кешируются отдельно по вендору и IP OLT на 5 минут.
`nocache=true` относится к ответу ONU и допускает переиспользование
настроек часов из этого кеша.

## Debug and Observability

Есть 2 независимых механизма:

### Response debug

`debug=true` в HTTP query:
- включает debug headers
- не меняет body response

### Runtime debug

`DEBUG=1` в environment:
- включает логи inventory resolution в stdout/stderr контейнера

Если нужен новый debug-путь, лучше не ломать response schema. Предпочтительный формат:
- headers для on-demand диагностики
- logs для runtime tracing

## Common Pitfalls

### 1. Не использовать `localhost` внутри контейнера для доступа к хосту

Нужно использовать:
- `host.docker.internal` на Docker Desktop
- или `extra_hosts` с `host-gateway`

### 2. Не забывать про `data/platforms.csv` в Docker image

Если меняется Dockerfile, нужно убедиться, что:
- `COPY data ./data`
остается на месте.

### 3. Не переносить vendor-specific CLI обратно в общий слой

`cli_client.py` уже был убран из общего слоя. Не возвращать такую архитектуру.

### 4. Не тащить inventory-логику в `VendorResolver`

Новый inventory source должен быть отдельным provider.

### 5. Не смешивать две модели списка ONU

`/onus` и `/onus-new` сейчас специально существуют параллельно для сравнения.
Не заменять одну другой без явного решения.

## Safe Extension Patterns

### Добавление нового vendor adapter

Нужно:
1. создать `app/vendors/<vendor>/`
2. реализовать adapter по `VendorProvider`
3. задать `vendor_tags`
4. подключить в `VendorRegistry`
5. проверить контракт `/onup` для основного опроса и CLI fallback, если он предусмотрен
6. добавить тесты на форматы времени конкретного оборудования, сохранение
   `last_offline` и `null` при невозможности определить время события

`tests/test_onup_event_time.py` показывает сквозные проверки заголовка для
свежего опроса, CLI fallback, попадания в кеш, старой записи без метки,
`nocache=true` и ошибки обновления.
Для адаптеров, читающих настройки часов, используйте сохранённые ответы
оборудования. Проверьте два OLT с разными смещениями и повторный опрос ONU
одного OLT в пределах TTL. Если адаптер поддерживает сезонные правила,
проверьте пропущенный и повторившийся локальный час.

### Добавление нового inventory source

Нужно:
1. реализовать `lookup_vendor`
2. вернуть `InventoryLookupResult`
3. добавить provider в `InventoryChain` в правильном порядке
4. покрыть тестами miss/match/error/timeout

### Добавление новых CLI команд для ZTE

Нужно:
1. обновить `ZTEAdapter.get_onu_cli`
2. добавить или изменить TextFSM template
3. обновить `parse_onu_cli_outputs`
4. обновить тесты parser

## Recommended Validation Commands

После заметных изменений запускать:

```bash
cd python_fastapi
PYTHONPATH=. python3 -m unittest discover -s tests -v
python3 -m py_compile app/core/*.py app/services/*.py app/vendors/zte/*.py app/inventory/*.py app/*.py tests/*.py
```

Если менялись зависимости или Docker packaging:

```bash
cd python_fastapi
docker compose build app
docker compose up -d
```

## Current Dependencies

- `fastapi`
- `uvicorn[standard]`
- `pysnmp`
- `netmiko`
- `textfsm`
- `redis`
- `zabbix-utils`
- `httpx`

## Good Next Steps

Логичные будущие задачи:
- добавить второй vendor adapter;
- сделать inventory source configuration более явной;
- добавить endpoint для диагностики inventory resolution отдельно от ONU API;
- покрыть integration-style тестами комбинации `debug + inventory + cache`;
- при необходимости вынести `platforms.csv` в управляемую внутреннюю базу данных или API.
