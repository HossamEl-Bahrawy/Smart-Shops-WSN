# Smart Shops · Wireless Energy and Air Quality Monitoring

**Two people are in the café. It’s 24 °C and the fan is off. A third person walks in. Should the fan start?**

Our controller recommends medium speed. If the café fills up to six people, it recommends high, even at the same temperature. We built a miniature café, salon and art gallery to see how occupancy, ventilation and electrical load change together.

[Watch the 1:43 video](https://raw.githubusercontent.com/HossamEl-Bahrawy/Smart-Shops-WSN/main/docs/city-preview.mp4) · [Try the dashboard without hardware](#getting-started) · [Explore the boards](#hardware-and-pcb-design) · [Read the paper](docs/manuscript.pdf)

![The three shops around the roundabout, with the gateway station on the left](docs/city.jpeg)

![ESP32-S3, ESP-NOW, C++, Python 3.12, Flask and SQLite](docs/figures/stack.svg)

## From the doorway to the dashboard

Look closely at the entrances. Each has two infrared beams. The order in which someone breaks them tells the ESP32-S3 whether to add a customer or subtract one. Every 20 seconds, each shop sends its count, current draw, temperature and humidity to the gateways. Shop 1 also reports a gas sensor reading.

| Glamour · Salon | Nova · Café | Art gallery | Gateway station |
|:---:|:---:|:---:|:---:|
| ![Salon](docs/figures/glamour.jpeg) | ![Café](docs/figures/nova.jpeg) | ![Gallery](docs/figures/gallery.jpeg) | ![Gateway station](docs/figures/gateway.jpeg) |

![The Flask dashboard in demo mode](docs/dashboard.png)

We built the dashboard around a question we could check after closing time. **When the last customer leaves, does the current drop?** Open a shop to compare the occupancy and current traces, then check the fan history. A load that stays high gives us a reason to investigate.

**DEMO** generates readings in the browser. **REAL DATA** shows packets received by Flask. A fan acknowledgement tells us what the firmware applied. We would need a tachometer to confirm the actual speed.

## System architecture

![Three ESP32-S3 nodes send readings to both gateways. The active gateway forwards them to Flask and carries fan commands back to the shops.](docs/figures/network.svg)

Both gateways acknowledge readings from the shops. Only the active one forwards them to Flask and polls for commands. The standby caches the latest reading from each shop. It expects a heartbeat every two seconds and uses a 15-second timeout to detect a possible failure.

## Hardware and PCB design

The circular footprint on the upper board is for the MQ-135 gas sensor. We left it off the boards for Shops 2 and 3. All three run the same firmware with a different shop ID.

| PCB layout and 3D render | Assembled boards |
|:---:|:---:|
| ![Two versions of the shop PCB](docs/figures/pcb.jpeg) | ![ESP32-S3 boards with the current sensors and fan drivers fitted](docs/figures/assembled.jpeg) |

| Component | What we read or drive |
| --- | --- |
| Two IR beams | Direction of travel through the doorway |
| DHT11 | Temperature and relative humidity every 2 seconds |
| ACS712-20A | Mean of 64 current samples every 1.5 seconds |
| MQ-135 on Shop 1 | Raw ADC reading every 5 seconds after a 3-minute warm-up |
| MOSFET fan driver | Three levels using 25 kHz PWM |

The MQ-135 gives us a relative signal. We have no calibration for individual gases or particulate matter.

[Node block diagram](docs/figures/node.png) · [GPIO and sampling table](docs/node-pins.csv) · [Firmware settings](ShopNode/NodeConfig.h)

## Wireless communication

We offset the three transmissions by 0, 100 and 200 ms so the nodes don’t all send at once.

What happens if the gateway receives a packet but the acknowledgement gets lost? After three seconds, the node sends the same shop ID and sequence number again. It can retry up to three times. Keeping that number unchanged lets the gateway recognise a duplicate.

[Packet fields](docs/telemetry.csv) · [Network timing](docs/network-timing.csv) · [Gateway firmware](CentralGateway/)

## Fan control and machine learning

The [controller](backend/fan_logic.py) starts in recommendation mode. It checks the rules in order using the temperature and validated occupancy from the same shop.

| Condition | Fan level |
| --- | --- |
| Temperature ≥ 30 °C or occupancy ≥ 6 | High |
| Temperature < 25 °C and occupancy ≤ 2 | Off |
| All other valid combinations | Medium |

The [fan driver](docs/fan-levels.csv) has a small detail that matters at startup. On Shops 1 and 3, a fan starting from rest at medium gets 600 ms at full duty before settling at about 66%.

### Why we tested 24.999 °C

We trained [OrMax](ormax_fan/) on the output of the rules above. It logs its predictions alongside the controller without sending commands.

The first test gave us **5,611 matches in 5,611 cases**. We had sampled temperatures in 0.1 °C steps, so we took a closer look at the two switching points.

With the shop empty, we swept from 19 to 37 °C in steps of 0.001 °C. This time we found **102 disagreements**. At 24.999 °C the rule still said off, but OrMax had already moved to medium. We kept the rules in control.

[Compare the boundary cases](docs/ormax-boundaries.csv) · [Inspect the validation data](reports/ormax_validation_results.json)

<details>
<summary>See the two switching points and the disagreement bands</summary>

![OrMax switches slightly earlier than the rule at both thresholds](docs/figures/ormax.png)

Of the 102 differences, 54 fell just below 25 °C and 48 just below 30 °C. This numerical test measures how closely the model follows the rules. It cannot tell us how much energy the shops would save.

</details>

## Results and validation

| Check | Result |
| --- | --- |
| Backend and Smart Logic, Python 3.12 | 564 tests passed |
| ESP32-S3 builds, Arduino ESP32 core 4.0.0 | Shop node (ID 2) and central gateway compiled |
| [Packet size check](scripts/verify_packet_size.py) | All tested packets fit the 250-byte ESP-NOW payload budget |
| Simulator, recommendation mode | 131 readings submitted, 132 decisions stored and 25 alerts recorded |

We ran these checks on a development computer. Measuring radio range, gateway takeover time and actual fan speed requires a separate hardware test.

## Getting started

### Try the dashboard without hardware

You can explore the dashboard without any boards. From the repository root, use Python 3.12 and PowerShell.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r backend/requirements.txt
$env:WSN_HOST = "127.0.0.1"
.\.venv\Scripts\python.exe backend/app.py
```

Open [localhost:5000/dashboard](http://localhost:5000/dashboard) and click **REAL DATA** to switch to **DEMO**. The browser generates the readings locally. Switch back to see the data received by Flask. With no gateway connected, the live view may be empty.

<details>
<summary>Connect the ESP32-S3 nodes and gateways</summary>

1. Select **ESP32S3 Dev Module** in Arduino IDE. Install ArduinoJson, DHT sensor library and Adafruit Unified Sensor.
2. In both [ShopNode](ShopNode/) and [CentralGateway](CentralGateway/), copy `WifiSecrets.h.example` to `WifiSecrets.h` locally and enter the same network credentials. Git ignores the local copies.
3. In [NodeConfig.h](ShopNode/NodeConfig.h), set the two gateway MAC addresses and flash a different `SHOP_ID` (1, 2 or 3) to each node. Check the pin assignments and calibrate the current sensors for your boards.
4. In [GatewayConfig.h](CentralGateway/GatewayConfig.h), enter the three shop MAC addresses, the peer gateway MAC and the backend computer’s LAN address in `LAPTOP_IP`. Flash each gateway with its own `GATEWAY_ID` (1 or 2). The example addresses are placeholders.
5. For live operation, bind Flask to the computer’s LAN address with `WSN_HOST` and restart it. Use a trusted, isolated network. The prototype uses plain HTTP and has no public-facing authentication layer.

Keep automatic dispatch disabled until you have verified the fan driver, PWM levels and command acknowledgements on your hardware. See [backend settings](backend/.env.example) for the control switches.

</details>

<details>
<summary>Run the tests and Python simulator</summary>

From the same PowerShell session, stop Flask with Ctrl+C before running the checks.

```powershell
.\.venv\Scripts\python.exe -m pip install -r backend/requirements-dev.txt
.\.venv\Scripts\python.exe -m pytest backend/tests smart_logic/tests -q
.\.venv\Scripts\python.exe simulator/run_simulation.py
```

The [Python simulator](simulator/run_simulation.py) exercises the processing logic independently of the browser demo. It writes the results to `simulator/output/`.

</details>

## Documentation

| Resource | Contents |
| --- | --- |
| [Project brochure](docs/brochure.pdf) | Tour of the miniature city and the hardware |
| [Team manuscript](docs/manuscript.pdf) | Circuit design, communication protocol, control logic and experiments |
| [City preview](docs/city-preview.mp4) | Short video introducing the project |
| [OrMax validation record](reports/ormax_validation_results.json) | Machine-readable checks and boundary cases |

## Team and supervision

Mohamed Hisham, Jihad Yasser, Mohamed Alaa, Malak Ikramy, Hossam Ahmed, Shahd Khaled and Mahmoud Mohamed

| [<img src="https://avatars.githubusercontent.com/u/215701899?s=120" width="60" alt="Mohamed Hisham">](https://github.com/MohamedElsadek3) | [<img src="https://avatars.githubusercontent.com/u/295545257?s=120" width="60" alt="Jihad Yasser">](https://github.com/JihadYasserr) | [<img src="https://avatars.githubusercontent.com/u/295400700?s=120" width="60" alt="Mohamed Alaa">](https://github.com/MohamedAlaaCommAI) | [<img src="https://avatars.githubusercontent.com/u/226555689?s=120" width="60" alt="Hossam Ahmed">](https://github.com/HossamEl-Bahrawy) | [<img src="https://avatars.githubusercontent.com/u/219504682?s=120" width="60" alt="Shahd Khaled">](https://github.com/Shahd-Khaled281) | [<img src="https://avatars.githubusercontent.com/u/261717791?s=120" width="60" alt="Mahmoud Mohamed">](https://github.com/mahmoudmohamedd1) |
|:---:|:---:|:---:|:---:|:---:|:---:|
| [Mohamed Hisham](https://github.com/MohamedElsadek3) | [Jihad Yasser](https://github.com/JihadYasserr) | [Mohamed Alaa](https://github.com/MohamedAlaaCommAI) | [Hossam Ahmed](https://github.com/HossamEl-Bahrawy) | [Shahd Khaled](https://github.com/Shahd-Khaled281) | [Mahmoud Mohamed](https://github.com/mahmoudmohamedd1) |

Supervised by **Dr. Shimaa Yousry**<br>
Communication Systems Engineering · Faculty of Engineering · Benha National University
