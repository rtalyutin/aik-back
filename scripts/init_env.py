"""Generate a private Compose environment once. Never write secrets to a log."""

import os
import secrets
from pathlib import Path


def main():
    root = Path(__file__).resolve().parents[1]
    content = (root / ".env.example").read_text()
    for name in ("POSTGRES_PASSWORD", "BIS_STATION_KEY", "BIS_DRIVER_KEY"):
        content = content.replace(name + "=\n", name + "=" + secrets.token_hex(32) + "\n")
    try:
        fd = os.open(root / ".env", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        raise SystemExit("Файл .env уже существует. Текущие ключи сохранены.") from None
    with os.fdopen(fd, "w") as f:
        f.write(content)
    print("Создан .env. Сохраните ключи в защищённом хранилище.")


if __name__ == "__main__":
    main()
