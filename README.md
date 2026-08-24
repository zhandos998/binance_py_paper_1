# Binance Forecast Lab

Интерактивный дашборд на Python для сравнения прогнозов цены закрытия Binance Spot.
Он использует только публичные read-only данные, поэтому API-ключ и аккаунт Binance
не нужны.

## Что внутри

- загрузка до 3 000 последних **закрытых** OHLCV-свечей с пагинацией;
- шесть подходов: наивный baseline, скользящее среднее, Holt, ARIMA, Ridge и
  Random Forest;
- единый отложенный многошаговый тест без перемешивания временного ряда;
- MAE, RMSE, нормированный RMSE, MAPE, sMAPE и точность направления;
- автоматический выбор лучшей модели по RMSE и повторное обучение на всей истории;
- свечной график, объём, сравнение прогнозов, эмпирический коридор и экспорт CSV.

## Быстрый запуск на Windows

Требуется Python 3.10–3.13. Рекомендуется Python 3.12 с
[python.org](https://www.python.org/downloads/); при установке отметьте
`Add python.exe to PATH`.

```powershell
cd C:\Users\Рахат\Desktop\zhandos\binance_py
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
python -m streamlit run app.py
```

Если PowerShell запрещает активацию окружения, запускать можно напрямую:

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m streamlit run app.py
```

Streamlit покажет локальный адрес, обычно `http://localhost:8501`.

## Как читать результаты

1. Выберите Spot-пару в формате Binance, например `BTCUSDT` или `ETHUSDT`.
2. Задайте интервал, историю, будущий горизонт и контрольный отрезок.
3. Последний контрольный отрезок полностью скрывается от моделей. Каждая модель
   строит его целиком из одной точки начала — это строже, чем случайный train/test.
4. Победителем считается модель с минимальным RMSE на этом отрезке.
5. Затем модели обучаются заново на всех закрытых свечах и прогнозируют будущее.

Наивная модель обязательна как ориентир: если сложные модели не обгоняют повторение
последней цены, их дополнительная сложность пока не дала пользы на выбранном участке.
Для серьёзного исследования стоит проверять результат на нескольких непересекающихся
временных окнах и учитывать комиссии и проскальзывание.

## Методы

| Метод | Что делает |
|---|---|
| Наивный | Повторяет последнее закрытие; baseline |
| Скользящее среднее | Рекурсивно усредняет последнее окно цен |
| Holt | Продолжает локальный затухающий линейный тренд |
| ARIMA | Выбирает порядок по AIC и моделирует логарифм цены |
| Ridge | Прогнозирует лог-доходность по лагам и агрегатам доходности |
| Random Forest | Нелинейно прогнозирует доходность по тем же признакам |

Полупрозрачный коридор вокруг лучшего прогноза построен по 5-му и 95-му
процентилям ошибок на контрольном отрезке. Это диагностический эмпирический коридор,
а не строгая вероятностная гарантия.

## Структура

```text
app.py                 Streamlit-интерфейс и графики
binance_client.py      публичный REST-клиент, пагинация, очистка свечей
forecasting.py         модели, контрольная проверка и метрики
tests/                 автономные тесты без сетевых запросов
requirements.txt       зависимости приложения
```

## Тесты

```powershell
python -m pip install -r requirements-dev.txt
python -m pytest -q
```

## Источник и ограничения

Свечи загружаются из официального public market-data endpoint
`https://data-api.binance.vision/api/v3/klines`. Клиент уважает лимит 1 000 строк
на запрос, делает ограниченные повторы для временных ошибок и исключает текущую
незакрытую свечу по времени сервера Binance.

Официальные источники: [документация Klines](https://developers.binance.com/docs/binance-spot-api-docs/rest-api/market-data-endpoints#klinecandlestick-data)
и [Market Data Only URLs](https://developers.binance.com/en/docs/products/spot/faqs/market_data_only).

Прогноз использует только прошлые цены и объёмы не включает в признаки. Он не знает
будущих новостей, состояния стакана, ликвидности и режима рынка. Это учебный и
аналитический инструмент, не торговый сигнал и не инвестиционная рекомендация.

---

# Futures Strategy Monitor

Отдельная часть проекта исследует **USDⓈ-M perpetual futures только с USDT**.
По умолчанию она работает без API-ключей и без ордеров в режиме paper trading.
Production-ордера намеренно запрещены кодом.

## Запуск из CMD без администратора

Первый запуск (создаёт `.venv` внутри папки и ставит зависимости только для текущего пользователя):

```cmd
cd /d "C:\Users\Рахат\Desktop\zhandos\binance_py"
setup.cmd
```

Один расчётный цикл:

```cmd
cd /d "C:\Users\Рахат\Desktop\zhandos\binance_py"
run_trading_once.cmd
```

Непрерывный worker и PnL-дашборд:

```cmd
cd /d "C:\Users\Рахат\Desktop\zhandos\binance_py"
start_trading.cmd
```

Откроется `http://127.0.0.1:8502`. Worker и дашборд работают под одним launcher;
для корректной остановки обоих достаточно один раз нажать `Ctrl+C` в окне CMD.
Сервер слушает только этот компьютер и не требует открытия порта в Windows Firewall.

## Фоновый режим и автозапуск Windows

Сначала остановите обычный `start_trading.cmd`: нажмите `Ctrl+C` в его окне. Затем один раз
запустите двойным щелчком:

```cmd
install_autostart.cmd
```

Скрипт не требует прав администратора. Он создаёт ярлык в автозагрузке текущего пользователя,
сразу запускает скрытый supervisor и закрытое окно CMD больше не нужно держать открытым.
Supervisor отдельно следит за worker и дашбордом: если один из них аварийно завершится, он
перезапустится с увеличивающейся паузой. Журнал находится в `logs/background.log`.

Управление выполняется двойным щелчком по нужному файлу:

| Файл | Действие |
|---|---|
| `status_background.cmd` | показать, работают ли supervisor, worker и дашборд |
| `open_dashboard.cmd` | открыть `http://127.0.0.1:8502` |
| `stop_background.cmd` | корректно остановить текущий фоновый запуск |
| `start_background.cmd` | снова запустить его без переустановки автозагрузки |
| `uninstall_autostart.cmd` | остановить программу и удалить её из автозагрузки |

После отключения электричества есть два отдельных условия:

1. Компьютер должен сам включиться. В BIOS/UEFI для этого обычно включают параметр
   `Restore on AC Power Loss` / `AC Back` = `Power On` (название зависит от платы).
2. Windows должна загрузиться и текущий пользователь должен войти в систему. Автозапуск без
   прав администратора срабатывает именно после входа пользователя, не на экране пароля.

Автоматический вход в Windows специально не настраивается: хранить пароль ради этого небезопасно.
Для непрерывной работы также отключите переход компьютера в сон при питании от сети; экран можно
выключать. После аварийного питания SQLite при следующем запуске откатывает незавершённую транзакцию,
а программа продолжает работу с сохранённой базой. В режиме Demo защитные заявки, уже принятые
Binance, остаются на бирже, но источник бесперебойного питания всё равно снижает риск разрыва между
входом и установкой защиты.

## Алгоритмы и учёт

- EMA Trend 24/96;
- Bollinger Mean Reversion;
- Donchian Breakout 48;
- Ridge Return Forecast.

5000 USDT делятся поровну между четырьмя независимыми виртуальными портфелями.
SQLite-база `data/trading.db` хранит universe, сигналы, позиции, сделки, комиссии,
equity, риск-блокировки и ошибки. Учитываются taker fee, adverse slippage, stop-loss
и take-profit. Новые входы блокируются при дневном убытке 2% или общей просадке 5%.

Список монет строится прозрачно: `TRADING`, `PERPETUAL`, `quoteAsset=USDT`,
`marginAsset=USDT`, возраст листинга, объём 24h, bid/ask spread и настраиваемый
`CORE_BASE_ASSETS`. По умолчанию хайповые токены вроде `TRUMP`/`PUMP` не входят в core-список;
вкладка «Монеты» показывает причину каждого исключения.

## Binance Demo/Testnet

**Не отправляйте API Secret в чат.** Откройте локальную конфигурацию:

```cmd
configure_testnet.cmd
```

Сначала оставьте ордера выключенными:

```dotenv
TRADING_MODE=testnet
TRADING_DATABASE=data/testnet.db
BINANCE_TESTNET_API_KEY=ваш_demo_key
BINANCE_TESTNET_API_SECRET=ваш_demo_secret
ENABLE_TESTNET_ORDERS=false
```

Сохраните `.env`, полностью перезапустите программу и выполните read-only проверку — она не
отправляет ордеров:

```cmd
check_testnet.cmd
```

Только после результата `Demo preflight: OK`, отсутствия чужих открытых позиций, проверки
One-way Mode и Single-Asset Mode можно зеркалировать ровно одну стратегию:

```dotenv
ENABLE_TESTNET_ORDERS=true
TESTNET_ORDER_CONFIRMATION=I_UNDERSTAND_TESTNET_ONLY
EXECUTION_STRATEGY=ema_trend
```

Допустимые ID: `ema_trend`, `bollinger_reversion`, `donchian_breakout`,
`ridge_forecast`. Demo-клиент принимает только `https://demo-fapi.binance.com`, проверяет
параметры через `/order/test`, округляет количество по биржевым фильтрам, закрывает позиции
с `reduceOnly` и после входа создаёт биржевые close-all `STOP_MARKET` и
`TAKE_PROFIT_MARKET` через Algo Service.

Перед первым циклом сверяются ключ, режим счёта, незавершённые заявки, локальные и биржевые
позиции. При неоднозначном состоянии программа останавливается и просит сверить Demo UI —
неизвестный ордер никогда не отправляется повторно вслепую. Testnet проверяет код и
дисциплину риска, но его искусственная ликвидность не доказывает будущую прибыль.
Production-ордера в проекте запрещены кодом.

Официальные источники: [Futures General Info](https://developers.binance.com/en/docs/products/derivatives-trading-usds-futures/general-info),
[Quick Start / Demo](https://developers.binance.com/en/docs/products/derivatives-trading-usds-futures/quick-start),
[Futures API reference](https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/rest-api),
[Trade and Algo Order API](https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/rest-api/trade).
