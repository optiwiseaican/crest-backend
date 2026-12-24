# Hardware bench scripts

Stand-alone scripts for checking the electronics on the Raspberry Pi. They are **not**
part of the backend and nothing in `app/` imports them. Stop the backend before running
one: they open the same I2C/SPI/serial devices.

| Script | What it does |
| --- | --- |
| `test_sensors.py` | Checks that the ADS1115 is reachable and prints raw readings |
| `phlive.py` | Prints the live electrode voltage |
| `calibrate_ph.py` | Console calibration experiment |
| `row_test_100.py` | Takes 100 raw ADC samples |
| `testNtc.py` | NTC thermistor test |
| `max31865.py` | MAX31865 RTD test |
| `printer.py` | Thermal printer test |
| `rpi_sensor_interface.py` | Older all-in-one monitoring loop |
| `ws_client.py` | Logs in and prints frames from the backend WebSocket |

Run from the repository root, e.g. `python tools/hardware/test_sensors.py`.
