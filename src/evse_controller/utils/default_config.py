"""Configuration written to ``data/config/config.yaml`` on first run.

The controller must be able to start without a user-supplied config file so a
fresh install can reach the web interface.  These defaults put the simulator
in charge and leave the real hardware settings empty, which is safe for a new
installation.
"""

DEFAULT_CONFIG = {
    "wallbox": {
        "url": "",
        "username": "",
        "password": "",
        "serial": "",
        "use_simulator": True,
        "simulator": {
            "initial_battery_level": 50,
            "battery_capacity_kwh": 50,
            "simulation_speed": 60,  # 60x speed (1 minute = 1 second)
        },
        "max_charge_current": 32,  # Maximum charging current (positive)
        "max_discharge_current": 32,  # Maximum discharging current (positive)
    },
    "shelly": {
        "primary_url": "",
        "secondary_url": "",
        "channels": {
            "primary": {
                "channel1": {
                    "name": "Primary Channel 1",
                    "abbreviation": "Pri1",
                    "in_use": True,
                    "power_scale": 1.0,
                },
                "channel2": {
                    "name": "Primary Channel 2",
                    "abbreviation": "Pri2",
                    "in_use": True,
                    "power_scale": 1.0,
                },
            },
            "secondary": {
                "channel1": {
                    "name": "Secondary Channel 1",
                    "abbreviation": "Sec1",
                    "in_use": True,
                    "power_scale": 1.0,
                },
                "channel2": {
                    "name": "Secondary Channel 2",
                    "abbreviation": "Sec2",
                    "in_use": True,
                    "power_scale": 1.0,
                },
            },
        },
        "grid": {
            "device": "primary",  # primary or secondary
            "channel": 1,  # 1 or 2
        },
        "evse": {
            "device": "",  # primary or secondary, empty if not used
            "channel": None,  # 1 or 2, None if not used
        },
    },
    "influxdb": {
        "url": "http://localhost:8086",
        "token": "",
        "org": "",
        "bucket": "powerlog",
        "enabled": False,
    },
    "charging": {
        "min_discharge_percent": 25,
        "max_charge_percent": 97,
        "solar_period_max_charge": 80,
        "startup_mode": "FREERUN",
        "startup_state": "FREERUN",
    },
    "logging": {
        "file_level": "INFO",
        "console_level": "WARNING",
    },
    "tariffs": {
        "ioctgo": {
            "buffer_floor_soc": 30,
            "buffer_ceiling_soc": 92,
            "bulk_floor_soc": 35,
            "bulk_ceiling_soc": 87,
        }
    },
    "planner": {
        "soft_soc": {
            "enabled": False,
            "floor_percent": 50,
            "ceiling_percent": 80,
            "low_penalty_p_per_percent_per_slot": 0.1,
            "high_penalty_p_per_percent_per_slot": 0.1,
            "max_penalty_p_per_slot": 3.0,
        }
    },
    "octopus": {
        "region": "K",
        "agile_import_product": "AGILE-24-10-01",
    },
}
