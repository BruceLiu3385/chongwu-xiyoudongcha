import json
import os
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
LOCAL_DIR = ROOT / ".local"
MYSQL_FILE = LOCAL_DIR / "mysql.json"


def local_values():
    source = ROOT / ".env.local"
    values = {}
    if source.is_file():
        for line in source.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                values[key.strip()] = value.strip()
    return {**values, **os.environ}


def mysql_config(values):
    stored = json.loads(MYSQL_FILE.read_text(encoding="utf-8")) if MYSQL_FILE.is_file() else {}
    return {
        "host": values.get("MYSQL_HOST", stored.get("host", "127.0.0.1")),
        "port": values.get("MYSQL_PORT", stored.get("port", 3306)),
        "name": values.get("MYSQL_DATABASE", stored.get("name", "xiyou_workbench")),
        "user": values.get("MYSQL_USER", stored.get("user", "root")),
        "password": values.get("MYSQL_PASSWORD", stored.get("password", "")),
    }


def save_mysql_config(config):
    LOCAL_DIR.mkdir(parents=True, exist_ok=True)
    temporary = MYSQL_FILE.with_suffix(".tmp")
    temporary.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
    temporary.replace(MYSQL_FILE)

