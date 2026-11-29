# MUST PV18 — локальний моніторинг без хмари

Телеметрії сонячного інвертора `MUST PV18-3524 PREM` через штатний Wi‑Fi логер Eybond, інтеграція в Home Assistant, енергетична статистика та сповіщення про зникнення/повернення мережі.

---

## 1. Проблема

Інвертор уміє віддавати дані через Wi‑Fi донгл, але за замовчуванням донгл надсилає їх у китайську хмару. Потрібно було:

1. Отримувати дані миттєво й локально, без хмари.
2. Не використовувати USB і не перемикати кабель.
3. Не писати жодних налаштувань в інвертор — тільки читати регістри.
5. Отримувати push про зникнення світла, повернення світла й тривалість відключення.

Готові рішення не підійшли:

| Варіант | Чому не спрацював |
|---|---|
| `PI30` protocol | MUST через Eybond-донгл говорить іншим фреймінгом |
| `smartess-poller` | Не розуміє формат `5E … FF 04` |
| `ha-smartess-local` | конфліктує з 5E-heartbeat донгла; інтеграцію відключено |
| MQTT YAML-сенсори HA | У HA 2026 більше не підтримуються |

---

## 2. Що зроблено — коротко

- Написано read-only Python-сервіс `must-wifi-poller` (systemd), який тримає TCP-з'єднання з донглом і опитує регістри `FC03`.
- Донгл перенаправлено на локальний сервер командою `set>server=<host>:8899;` — **це команда донглу, не інвертору**.
- Сервіс віддає поточний стан як JSON: `http://127.0.0.1:8125/state`.
- У Home Assistant додано **20 REST-сенсорів**, дашборд **«MUST інвертор»**, конфіг вкладки **«Енергія»**.
- Додано автоматизації з прапорцем стану, таймером відключення й push на телефон.
- Інвертор ніколи не отримує записів — у коді використовується тільки функція `3` (Read Holding Registers).

---

## 3. Архітектура

```mermaid
flowchart LR
    INV["MUST PV18-3524 PREM"] -->|внутрішній Modbus-порт| DONGLE["Eybond Wi-Fi dongle<br/>192.168.0.46"]
    DONGLE -->|"UDP 58899 → set>server=...<br/>TCP 8899 → Modbus tunnel"| POLLER["must-wifi-poller<br/>Python 3, systemd"]
    POLLER -->|"HTTP JSON :8125/state"| HA["Home Assistant<br/>Docker, network=host"]
    HA --> SENS["20 REST-сенсорів<br/>sensor.must_*"]
    HA --> DASH["Дашборд<br/>«MUST інвертор»"]
    HA --> ENERGY["Вкладка «Енергія»<br/>grid / solar / battery / load"]
    HA --> AUTO["3 автоматизації"]
    AUTO --> P1["Xiaomi M2101K6G"]
    AUTO --> P2["Samsung SM-A175F"]
```

---

## 4. Як ідуть дані — покроково

1. Донгл слухає UDP `58899`. Йому один раз (і періодично знову) надсилається:
   ```
   set>server=192.168.0.180:8899;
   ```
2. Донгл встановлює TCP-з'єднання з `192.168.0.180:8899`.
3. Poller шле `timesync`-кадр і далі опитує регістри групами: 3 с / 10 с / 60 с.
4. Відповідь перевіряється: адресаslave, функція `3`, CRC16, кількість байтів.
5. Значення потрапляють у словник `STATE` у пам'яті процесу.
6. HTTP-обробник на `8125` додає `age`, `online`, `ts` і віддає JSON.
7. Home Assistant раз на 3/10/60 секунд робить GET до цього JSON і оновлює сенсори.
8. Автоматизації реагують на сенсори; сенсори з `device_class: energy` ідуть у статистику Energy.

> Важливо: у poller **немає бази даних**. Усе живе в RAM; після рестарту дані збираються заново за 2–3 секунди. Історію зберігає вже Home Assistant (`home-assistant_v2.db`).

---

## 5. Протокол

Кадр донгла:

```
5E  <id>  00 01  <len_hi> <len_lo>  FF 04  <Modbus RTU>
 │    │     │       │         │       │
 │    │     │       └─ довжина payload (2 байти)
 │    │     └─ службове поле
 │    └─ лічильник повідомлень (зростає, щоб зіставити відповідь)
 └─ початок кадру
```

Modbus-запит:

```
<slave=04> <func=03> <addr_hi> <addr_lo> <count_hi> <count_lo> <CRC_lo> <CRC_hi>
```

Швидкість 19200 8N1. Читання — **тільки `FC03`**.

```python
def mb_read(addr, count):
    p = bytes([4, 3, addr >> 8, addr & 0xFF, count >> 8, count & 0xFF])
    c = crc16(p)
    return p + bytes([c & 0xFF, c >> 8])
```

---

## 6. Карта регістрів

| Адреса | К-ть | Ключі в JSON | Масштаб |
|---|---:|---|---|
| `25205` | 3 | `battery_voltage`, `inverter_voltage`, `grid_voltage` | × 0.1 В |
| `25215` | 2 | `load_power`, `load_percent` | Вт, % |
| `25201` | 1 | `work_state` | 0…6 |
| `113` | 2 | `battery_soc`, `battery_soh` | % |
| `15205` | 4 | `pv_voltage`, `battery_voltage_charger`, `charge_current`, `charge_power` | × 0.1 |
| `25213` | 3 | `p_inverter`, `p_grid`, `p_load` | Вт (див. обмеження) |
| `25225` | 2 | `inverter_frequency`, `grid_frequency` | × 0.01 Гц |
| `20000` | 1 | `model_code` | `20566` → PV1800 |

Лічильники енергії (кожен — 2 регістри):

| Адреса | Ключ |
|---|---|
| `25245` | `charger_energy` |
| `25247` | `discharger_energy` |
| `25249` | `buy_energy` |
| `25251` | `sell_energy` |
| `25253` | `load_energy` |
| `15217` | `solar_energy` |

Декодування kWh у MUST:

```python
kwh = high_word * 1000 + low_word * 0.1
# [1, 7484] → 1748.4 kWh
```

`work_state` перетворюється на текст:

```
poweron, selftest, offgrid, grid_tie, bypass, stop, grid_charging
```

---

## 7. Компоненти

| Файл | Роль |
|---|---|
| `poller.py` (`/opt/must_wifi_poller.py`) | Modbus-читач, TCP :8899, HTTP JSON :8125 |
| `must-wifi-poller.service` | systemd: `Restart=always`, `RestartSec=5` |
| `configuration.yaml` | 20 REST-сенсорів, `input_boolean`, `input_datetime` |
| `automations.yaml` | 3 автоматизації |
| `.storage/lovelace_dashboards` | пункти сайдбару: «Мапа», «MUST інвертор» |
| `.storage/lovelace.must` | картки дашборду |
| `.storage/energy` | конфіг вкладки «Енергія» |
| `.storage/core.entity_registry` | реєстр сутностей |
| `home-assistant_v2.db` | історія станів і статистика |

---

## 8. Сутності Home Assistant

| Група | Сенсори |
|---|---|
| Напруга | `must_grid_voltage`, `must_battery_voltage`, `must_inverter_voltage`, `must_pv_voltage` |
| Потужність | `must_load_power`, `must_charge_power`, `must_inverter_power`, `must_grid_power` |
| Відсотки | `must_battery_soc`, `must_battery_soh`, `must_load_percent` |
| Стан | `must_work_state`, `must_data_age` |
| Енергія | `must_grid_buy_energy`, `must_grid_sell_energy`, `must_solar_energy`, `must_battery_charge_energy`, `must_battery_discharge_energy`, `must_load_energy` |

Приклад оголошення сенсора:

```yaml
sensor:
  - platform: rest
    resource: http://127.0.0.1:8125/state
    name: MUST Grid Voltage
    unique_id: must_wifi_grid_voltage
    value_template: "{{ value_json.grid_voltage }}"
    unit_of_measurement: "V"
    device_class: voltage
    state_class: measurement
    scan_interval: 3
```

Для kWh використовується `state_class: total_increasing`, для SoC — `device_class: battery`.

---

## 9. Вкладка «Енергія»

```yaml
energy_sources:
  - type: grid            # buy_energy / sell_energy
  - type: solar           # solar_energy
  - type: battery         # discharge / charge + stat_soc
device_consumption:
  - sensor.must_load_energy + sensor.must_load_power
```

HA формує **годинні** стовпці: перший з'являється о 23:00, добові — після опівночі. Сирі kWh-сенсори оновлюються раз на 60 с, короткострокова статистика — раз на 5 хв.

---

## 10. Автоматизації

### `must_power_out_wifi` — зникнення мережі

**Тригери:** `grid_voltage < 180 В` **або** `work_state == offgrid`, тривалість **8 с**.  
**Умови:** `data_age < 30`, прапорець `must_grid_out == off`.  
**Дії:** прапорець → `on`, записати час у `input_datetime.must_power_out_start`, push, persistent notification.

```
 Вимкнення мережі
Батарея 87 %.
```

### `must_power_back_wifi` — повернення мережі

**Тригери:** `grid_voltage > 200 В` **або** `work_state in [bypass, grid_tie, grid_charging]`, тривалість **10 с**.  
**Умови:** `data_age < 30`, прапорець `on`.  
**Дії:** прапорець → `off`, push із напругою, `%` батареї й тривалістю, закрити persistent notification.

```
 Мережа
Напруга мережі 251.7 В. Батарея 79 %. Відключення тривало 48 хв 29 с.
```

Тривалість рахується з `input_datetime.must_power_out_start`:

```jinja
{% set ts = state_attr('input_datetime.must_power_out_start','timestamp') %}
{% set secs = (as_timestamp(now()) - ts) | int if ts is not none else 0 %}
{% set h = secs // 3600 %}{% set m = (secs % 3600) // 60 %}{% set s = secs % 60 %}
{% if h > 0 %}{{ h }} год {{ m }} хв{% elif m > 0 %}{{ m }} хв {{ s }} с{% else %}{{ s }} с{% endif %}
```

### `must_poller_offline`

`data_age > 90 с` протягом 1 хвилини → `⚠️ MUST моніторинг офлайн`.

**Чому прапорець?** Щоб після перезавантаження HA не прийшло хибне «світло повернулося» і не дублювалися push.

**Чому `data_age < 30`?** Щоб не сповіщати про аварію, коли просто зник зв'язок із донглом.

**Сервіси сповіщень:** `notify.mobile_app_m2101k6g` (Xiaomi) і `notify.mobile_app_natalia` (Samsung). У поточному конфігу «Повернення» та «Офлайн» йдуть на обидва пристрої, «Зникнення» — на Samsung.

---

## 11. Швидкий старт

```bash
# 1. Сервіс читача
sudo cp poller.py /opt/must_wifi_poller.py
sudo cp must-wifi-poller.service /etc/systemd/system/
sudo systemctl enable --now must-wifi-poller

# 2. Перевірка JSON
curl -s http://127.0.0.1:8125/state | python3 -m json.tool

# 3. Налаштування донгла (тільки донгла!)
printf 'set>server=192.168.0.180:8899;' | nc -u 192.168.0.46 58899

# 4. Home Assistant: покласти YAML у /config, перезапустити
docker restart homeassistant
```

Змінні для публічного репо виносяться в `.env`:

```dotenv
MUST_SERVER_HOST=192.168.0.180
DONGLE_HOST=192.168.0.46
TCP_PORT=8899
HTTP_PORT=8125
```

---

## 12. Перевірка й діагностика

```bash
systemctl status must-wifi-poller
journalctl -u must-wifi-poller -f
curl -s http://127.0.0.1:8125/state | python3 -m json.tool
docker logs -f homeassistant
```

У HA: **Developer Tools → States** → фільтр `sensor.must_`.

| Симптом | Причина / ліки |
|---|---|
| `age` росте | донгл відвалився; poller сам переаннонсує і перепідключиться |
| сенсор `unavailable` | `systemctl restart must-wifi-poller`, потім `docker restart homeassistant` |
| push не прийшов на Samsung | перелогін у застосунку HA, увімкнути сповіщення, зняти оптимізацію батареї |
| графік Energy порожній | зачекати до 23:00 (годинний бакет) |

---

## 13. Результати

| Метрика | Значення |
|---|---|
| Сенсорів у HA | 20 |
| Регістрів у poll-циклі | 18 груп/полів |
| Період швидкої телеметрії | 3 с |
| Період енергії | 60 с |
| Затримка сповіщення | 8–10 с |
| `age` у нормі | 0.1–3 с |
| Записів в інвертор | **0** |
| Хмарних сервісів | **0** |

---

## 14. Відомі обмеження

- `p_inverter` / `p_grid` (`25213`) іноді віддають нестабільні значення (~64 кВт). Сенсори лишилися, але з дашборду прибрані й у логіці не використовуються.
- Після старту HA REST-сенсори можуть кілька секунд читати порожній JSON — у логах будуть тимчасові `ValueError`; потім усе відновлюється.
- Energy будує годинні бакети — перші графіки не миттєві.
- Проєкт залежить від Wi‑Fi донгла; якщо він зник, `data_age` росте й приходить окреме сповіщення.

---

## 15. Безпека

- У коді використовується тільки `FC03` (Read Holding Registers) — записів в інвертор немає.
- `set>server=...` надсилається **тільки донглу**, не інвертору.
- Усі дані лишаються в локальній мережі; хмара не використовується.

---

## 16. Скріншоти

Сповіщення про зникнення світла з відсотком батареї:

![Сповіщення про відключення](screenshots/notification.jpg)

