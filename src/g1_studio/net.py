"""Сетевые интерфейсы Linux — чтобы подсказать, куда подключён G1.

Реальный G1 обычно живёт в сети 192.168.123.0/24 (сам робот — 192.168.123.164).
Здесь только чтение адресов, ничего не меняем.
"""
from __future__ import annotations

import fcntl
import socket
import struct

SIOCGIFADDR = 0x8915


def interface_ip(name: str) -> str | None:
    """IPv4-адрес интерфейса или None (нет адреса/интерфейса)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        raw = fcntl.ioctl(s.fileno(), SIOCGIFADDR, struct.pack("256s", name.encode()[:15]))
        return socket.inet_ntoa(raw[20:24])
    except OSError:
        return None
    finally:
        s.close()


def interfaces() -> dict[str, str | None]:
    """{имя интерфейса: IPv4 или None} — в порядке системы."""
    return {name: interface_ip(name) for _index, name in socket.if_nameindex()}


def robot_interfaces() -> list[str]:
    """Интерфейсы, чей адрес похож на сеть Unitree G1 (192.168.123.x)."""
    return [name for name, ip in interfaces().items() if ip and ip.startswith("192.168.123.")]
