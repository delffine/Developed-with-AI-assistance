# AI-официант кафе --- рабочее саммари

**Дата контрольной точки:** 04.12.2026\
**Статус:** Telegram/VK, оформление заказов, уведомление дежурного,
Bitrix24 и ограничения по доступности проверены.

## 1. Стек и архитектура

-   n8n в Docker на Windows.
-   PostgreSQL 15, управление через DBeaver.
-   Telegram-бот и сообщество VK подключены к общему AI Agent.
-   AI Gateway: PlusVibe, OpenAI-compatible API.
-   Текущая модель: `deepseek-v4.1-flash-1017-fast`.
-   Bitrix24 CRM подключён через входящий вебхук.
-   Инструменты AI Agent работают с PostgreSQL.

Кафе в текстах называем просто **«кафе»**. Не использовать название «На
огне».

## 2. Входящие сообщения

Ноды: - `Входящие сообщения от клиента` --- Telegram Trigger. -
`VK Community Trigger` --- событие `message_new`. -
`Универсальное входящее` --- объединяет каналы.

Унифицированные поля: `platform`, `chatId`, `userId`, `peerId`,
`userMessage`, `sessionId`, `logStartedAt`, `logInputMessage`.

Telegram и VK используют одного AI Agent. Ответ маршрутизируется через
`Выходной switch` в исходный канал.

## 3. Таблица `service_settings`

Структура:

``` sql
CREATE TABLE service_settings (
    key TEXT PRIMARY KEY,
    value JSONB NOT NULL,
    description TEXT,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
```

Основные настройки: - `enable_service` --- мягкое
включение/отключение. - `primary_model`, `fallback_models`. -
`free_delivery_threshold`. - `delivery_cost_below_threshold`. -
`max_message_length`. - `system_prompt`. - `tg_for_orders` --- Telegram
chat ID дежурного. - `kitchen_open_time` --- сейчас `"08:00"`. -
`kitchen_close_time` --- сейчас `"22:00"`.

Отдельная настройка часового пояса не используется. Важно: JS в n8n
использует локальное время среды n8n (`new Date()`), а SQL
`confirm_order` --- `LOCALTIME` сессии PostgreSQL. Их часовые пояса
нужно сверить, чтобы проверки не расходились.

## 4. Входная часть и байпас

Текущая схема:

``` text
Telegram Trigger ─┐
                  ├─> Универсальное входящее
VK Trigger ───────┘
        |
Загрузка настроек (PostgreSQL)
        |
Предобработка
        |
IF: can_processing?
   ├─ TRUE  -> Контекст для AI Agent -> AI Agent
   └─ FALSE -> Байпас
```

### `Загрузка настроек`

SQL:

``` sql
SELECT key, value
FROM service_settings
ORDER BY key;
```

Настройки ноды: - `Always Output Data` включено. - `On Error`:
`Continue (using regular output)`.

При ошибке подключения PostgreSQL нода передаёт объект `error` дальше, а
workflow не останавливается.

### `Предобработка`

Сохраняет прежние поля для совместимости: - `systemPrompt` -
`primaryModel` - `fallbackModels` - `freeDeliveryThreshold` -
`deliveryCostBelowThreshold` - `maxMessageLength`

Новые поля: - `databaseAvailable` - `can_processing` -
`can_accept_orders` - `bypass_reason` - `bypass_reply` -
`order_restriction_reason` - `kitchenOpenTime` - `kitchenCloseTime`

Логика:

  Ситуация                                         can_processing   can_accept_orders
  ---------------------------------------------- ---------------- -------------------
  База доступна, сервис включён, кухня открыта               true                true
  База доступна, сервис включён, кухня закрыта               true               false
  `enable_service = false`                                  false               false
  База недоступна / настройки не получены                   false               false

Причины байпаса: - `database_unavailable` - `service_disabled`

Причины запрета заказов: - `kitchen_closed` - `kitchen_schedule_missing`

Проверены три входных сценария: 1. База доступна, сервис включён. 2.
База недоступна --- байпас срабатывает. 3. `enable_service = false` ---
байпас срабатывает.

При закрытой кухне AI продолжает консультировать,
`can_accept_orders = false`.

## 5. AI Agent и Structured Output Parser

Системный промпт хранится в `service_settings` под ключом
`system_prompt` (JSONB).

Промпт содержит правила защиты от prompt injection, поиска блюд, работы
с корзиной, статуса заказа, номера заказа, подтверждения заказа и режима
кухни.

Подключён `Structured Output Parser` с JSON Schema:

``` json
{
  "type": "object",
  "properties": {
    "replyText": {
      "type": "string"
    },
    "orderStatus": {
      "type": ["string", "null"],
      "enum": ["processing", "confirmed", null]
    },
    "orderNumber": {
      "type": ["integer", "null"]
    }
  },
  "required": ["replyText", "orderStatus", "orderNumber"],
  "additionalProperties": false
}
```

AI Agent возвращает объект, а не JSON внутри текстовой строки. Пример:

``` json
{
  "replyText": "Заказ №20 оформлен!",
  "orderStatus": "confirmed",
  "orderNumber": 20
}
```

Обычный ответ:

``` json
{
  "replyText": "Добрый день! Чем могу помочь?",
  "orderStatus": null,
  "orderNumber": null
}
```

### `Подготовка ответа клиенту`

Обновлена для поддержки структурированного объекта и старого формата
JSON-строки. Извлекает `replyText`, `orderStatus`, `orderNumber`,
проверяет ошибки, ограничивает длину ответа, рассчитывает время
обработки и формирует `log`.

Если заказ подтверждён, но номер отсутствует, `orderStatus = confirmed`
не сбрасывается, чтобы не потерять ветку уведомления/CRM; проблема
записывается в журнал.

Проверено: AI Agent вернул `orderStatus = "confirmed"` и
`orderNumber = 20`.

## 6. Оформление заказа и подтверждение

Правильная последовательность: 1. Покупатель сообщает о желании оформить
заказ. 2. AI собирает имя, телефон, адрес и при необходимости
время/комментарий. 3. Вызывает `save_delivery_details`. 4. Получает
актуальную корзину через `get_cart`. 5. Показывает состав, стоимость
блюд, доставку, итог и данные доставки. 6. Задаёт прямой вопрос:
«Подтверждаете оформление заказа?» 7. Только после явного положительного
ответа вызывает `confirm_order`.

Фразы «оформляй заказ» и «хочу заказать» сами по себе не являются
финальным подтверждением. При изменении состава или данных агент должен
обновить информацию, заново показать итог и запросить подтверждение.

## 7. Защита при закрытой кухне

Одних инструкций системного промпта оказалось недостаточно: AI Agent
однажды оформил заказ при `can_accept_orders = false`.

Поэтому добавлена техническая защита в SQL-инструмент `confirm_order`.

SQL проверяет `kitchen_open_time`, `kitchen_close_time` и `LOCALTIME`
PostgreSQL.

Если кухня закрыта: - `INSERT INTO orders` не выполняется; - позиции не
переносятся в `order_items`; - корзина не закрывается; - возвращается
`result = 'kitchen_closed'`; - `order_id` и прочие поля заказа ---
`NULL`.

Если кухня открыта, выполняется прежняя логика: блокировка активной
корзины и позиций, проверки корзины/телефона/адреса, расчёт доставки,
создание заказа, перенос позиций, закрытие корзины и возврат `order_id`
и сумм.

Параметры `confirm_order` не изменились:

``` javascript
{{
  [
    $('Контекст для AI Agent').first().json.chatId,
    $('Предобработка').first().json.config.free_delivery_threshold,
    $('Предобработка').first().json.config.delivery_cost_below_threshold
  ]
}}
```

### Проверка закрытой кухни

Проведён тестовый диалог: 1. Клиент собрал корзину. 2. Агент показал
итог и запросил подтверждение. 3. Клиент подтвердил оформление. 4.
`confirm_order` вернул `kitchen_closed`. 5. Агент сообщил, что кухня
закрыта и заказ принять не может. 6. Корзина осталась сохранённой. 7.
Клиент смог запросить содержимое корзины.

Проверка успешна. После открытия кухни ещё нужно проверить, что клиент
может продолжить оформление сохранённой корзины.

## 8. Уведомление дежурному и Bitrix24

Ветка: - `Готовый заказ дежурному` --- IF по
`orderStatus == confirmed`. - TRUE → `Оформленный заказ` (PostgreSQL) →
`Подготовка ответа дежурному`. - Из неё две ветки: Telegram дежурному и
HTTP Request в Bitrix24.

### Получение данных заказа

`Оформленный заказ` получает запись по `orderNumber` из `orders` и
позиции из `order_items`.

Данные заказа: `id`, `chat_id`, `customer_name`, `customer_phone`,
`delivery_address`, `delivery_time`, `customer_comment`, `subtotal`,
`delivery_cost`, `total`, `created_at`, `confirmed_at`.

Данные позиций: `product_name`, `quantity`, `unit_price`, `line_total`.

В SQL-запросе для сортировки использовалось `oi.id`; если такого поля
нет, заменить сортировку на `oi.product_id`.

### `Подготовка ответа дежурному`

Формирует отдельные поля заказа, массив `items`, текст `notification`
для Telegram и объект `bitrix`.

Telegram Text:

``` javascript
{{ $json.notification }}
```

### Bitrix24

Используется REST 3.0 метод `crm.item.add.json`.

HTTP Request: - Method: POST. - Body Content Type: JSON. - JSON Body:

``` javascript
{{ $json.bitrix }}
```

Объект `bitrix` формируется в Code-ноде. HTTP Request только отправляет
его.

В объекте используются: - `entityTypeId: 1` --- лид. - `fields.title`
--- `Заказ №20 из кафе`. - `fields.name` --- имя. - `fields.fm` ---
телефон (`typeId: PHONE`, `valueType: MOBILE`). - `fields.comments` ---
состав заказа, адрес, время, комментарий, суммы. - `fields.opportunity`
--- итоговая сумма. - `fields.currencyId` --- RUB. -
`fields.sourceDescription` --- канал Telegram/VK. -
`fields.originatorId` --- `AI_WAITER`. - `fields.originId` --- номер
заказа PostgreSQL.

Лид успешно создан и проверен в Bitrix24: название, сумма 1 440 ₽, имя,
телефон, канал Telegram, номер заказа в комментарии и ответственный
заполнены.

## 9. Контрольная точка на 04.12.2026

Работает и проверено: - единый вход Telegram/VK; - общий AI Agent; -
загрузка настроек PostgreSQL; - байпас при недоступности БД; - байпас
при `enable_service = false`; - круглосуточная консультация по меню; -
ограничение приёма заказов по расписанию кухни; - обязательное
подтверждение заказа; - SQL-защита `confirm_order` при закрытой кухне; -
сохранение корзины при отказе из-за закрытой кухни; - Structured Output
Parser; - возврат номера заказа; - уведомление дежурному; - создание
лида Bitrix24.

## 10. Что осталось проверить / улучшить

1.  Проверить оформление сохранённой корзины после открытия кухни.
2.  Сверить часовые пояса n8n и PostgreSQL: JS использует локальное
    время n8n (`new Date()`), SQL --- `LOCALTIME` PostgreSQL. Они должны
    совпадать.
3.  Проверить, что при `result = 'kitchen_closed'` AI Agent не
    устанавливает `orderStatus = "confirmed"` и корректно объясняет
    отказ.
4.  При необходимости вывести позиции заказа в Bitrix24 отдельными
    товарными строками на вкладке «Товары», а не только в комментарии.

## 11. Рабочие предпочтения

-   Работать поэтапно: одно изменение → тест → следующий шаг.
-   Сохранять существующую архитектуру, не делать ненужный рефакторинг.
-   Использовать точные названия нод и готовые SQL/JavaScript-фрагменты.
-   Если актуальная версия кода неизвестна, сначала запросить её.
-   Не смешивать этот проект с другими n8n-проектами.
