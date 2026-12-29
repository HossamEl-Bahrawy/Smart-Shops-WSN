# Smart Shops · Wireless Sensor Network

**Three ESP32-S3 shop nodes, a pair of gateways and a Flask dashboard.** We built a miniature shopping district at Benha National University to explore a simple question. When the last customer leaves a shop, does its electrical load drop too?

[Watch the city preview (1 min 43 s)](https://raw.githubusercontent.com/HossamEl-Bahrawy/Smart-Shops-WSN/main/docs/city-preview.mp4) · [Project brochure](docs/brochure.pdf) · [Team manuscript](docs/manuscript.pdf) · [Run the demo](#run-the-demo)

![Our miniature city with the three shops and the gateway station](docs/city.jpeg)

## From the doorway to the dashboard

A pair of infrared beams at each entrance gives us the direction of travel. We combine the resulting occupancy estimate with temperature, humidity and current readings. That lets us flag a shop that still draws current after closing and see whether the room is warm enough to need ventilation.

| Hardware | What we use it for |
| --- | --- |
| Two IR beams | Count entries and exits from the order in which the beams break |
| DHT11 | Measure air temperature and relative humidity |
| ACS712-20A | Track current draw in each shop |
| MQ-135, Shop 1 only | Track changes in the raw gas sensor signal |
| MOSFET and PWM fan | Apply one of three fan levels |

Current alone cannot establish energy savings. The MQ-135 readings are uncalibrated and do not measure PM2.5.

```mermaid
flowchart LR
  N["Shops 1–3<br/>ESP32-S3"] <-->|ESP-NOW| G["Active gateway"]
  N <-->|ESP-NOW| B["Standby gateway"]
  G <-.->|Heartbeat| B
  G <-->|Wi-Fi / HTTP| F["Flask + SQLite"]
  B -.->|After takeover| F
  F <-->|Events and controls| D["Dashboard"]
```

## Run the demo

You can explore the dashboard without any boards. From the repository root, use Python 3.12 and PowerShell.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r backend/requirements.txt
$env:WSN_HOST = "127.0.0.1"
.\.venv\Scripts\python.exe backend/app.py
```

Open [localhost:5000/dashboard](http://localhost:5000/dashboard) and click **REAL DATA** to switch to **DEMO**. The browser generates the readings locally. Switch back to see the data received by Flask. With no gateway connected, the live view may be empty.

![Dashboard showing simulated readings for the three shops](docs/dashboard.png)

## How the fan level changes

At 24 °C with two customers, the fan recommendation is off. A third customer moves it to medium. Six customers trigger high even if the temperature stays at 24 °C.

| First matching condition for valid inputs | Fan level |
| --- | --- |
| Temperature ≥ 30 °C or occupancy ≥ 6 | High |
| Temperature < 25 °C and occupancy ≤ 2 | Off |
| Otherwise | Medium |

The [controller](backend/fan_logic.py) starts in recommendation mode. The [OrMax model](ormax_fan/) runs alongside the rules and cannot issue commands. We trained it on rule-generated labels, so agreement measures how closely it reproduces the rules. Field measurements would be needed to evaluate comfort or energy savings.

## Connect the hardware

Quick references from our [manuscript](docs/manuscript.pdf) · [Node pins](docs/node-pins.csv) · [Telemetry fields](docs/telemetry.csv) · [Network timing](docs/network-timing.csv)


1. Select **ESP32S3 Dev Module** in Arduino IDE. Install ArduinoJson, DHT sensor library and Adafruit Unified Sensor.
2. In both [ShopNode](ShopNode/) and [CentralGateway](CentralGateway/), copy `WifiSecrets.h.example` to `WifiSecrets.h` locally and enter the same network credentials. Git ignores the local copies.
3. In [NodeConfig.h](ShopNode/NodeConfig.h), set the two gateway MAC addresses and flash a different `SHOP_ID` (1, 2 or 3) to each node. Check the pin assignments and calibrate the current sensors for your boards.
4. In [GatewayConfig.h](CentralGateway/GatewayConfig.h), enter the three shop MAC addresses, the peer gateway MAC and the backend computer’s LAN address in `LAPTOP_IP`. Flash each gateway with its own `GATEWAY_ID` (1 or 2). The example addresses are placeholders.
5. For live operation, bind Flask to the computer’s LAN address with `WSN_HOST` and restart it. Use a trusted, isolated network. The prototype uses plain HTTP and has no public-facing authentication layer.

Keep automatic dispatch disabled until you have verified the fan driver, PWM levels and command acknowledgements on your hardware. See [backend settings](backend/.env.example) for the control switches.

## Tests and simulation

From the same PowerShell session, stop Flask with Ctrl+C before running the checks.

```powershell
.\.venv\Scripts\python.exe -m pip install -r backend/requirements-dev.txt
.\.venv\Scripts\python.exe -m pytest backend/tests smart_logic/tests -q
.\.venv\Scripts\python.exe simulator/run_simulation.py
```

The [Python simulator](simulator/run_simulation.py) exercises the processing logic independently of the browser demo. It writes the results to `simulator/output/`.

### Verification

| Check | Result |
| --- | --- |
| Backend and Smart Logic, Python 3.12 | 564 tests passed |
| ESP32-S3 builds, Arduino ESP32 core 4.0.0 | Shop node (ID 2) and central gateway compiled |
| [Packet size check](scripts/verify_packet_size.py) | All tested packets fit the 250-byte ESP-NOW payload budget |
| Simulator, recommendation mode | 131 readings submitted, 132 decisions stored and 25 alerts recorded |

These checks ran on a development computer. They cover software behavior and compilation. They do not establish physical fan response, wireless range or failover time.

## Team

[Mohamed Hisham](https://github.com/MohamedElsadek3), Jihad Yasser, [Mohamed Alaa](https://github.com/MohamedAlaaCommAI), Malak Ikramy, Hossam Ahmed, [Shahd Khaled](https://github.com/Shahd-Khaled281) and Mahmoud Mohamed

Communication Systems Engineering · Faculty of Engineering · Benha National University  
Supervised by Dr. Shimaa Yousry
