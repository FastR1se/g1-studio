"""Связь с роботом по DDS — с симулятором и с настоящим G1.

Симулятор (unitree_sim_isaaclab, MuJoCo-стенд):
  команда  — rt/run_command/cmd, строка "[vx, vy, wz, height]". Сим сбрасывает её после
             каждого чтения, поэтому Controller шлёт её 100 Гц;
  ориентация — rt/lowstate (LowState_ unitree_hg), imu_state.quaternion, порядок xyzw.

Реальный G1:
  команда  — высокоуровневый сервис sport через unitree_sdk2py.g1.loco.g1_loco_client.LocoClient
             (SetVelocity с ограниченным временем действия: пропала связь — робот встал);
  ориентация — тот же rt/lowstate, но кватернион в порядке wxyz;
  высота корпуса приложением не меняется: для реального робота это делает пульт/приложение Unitree.

Упало приложение — робот встал: у сима команда живёт один шаг, у реального G1 — duration секунд.
"""
from __future__ import annotations

import logging
import math
import threading
import time

log = logging.getLogger("g1studio.dds")

_factory_lock = threading.Lock()
_factory_domain: int | None = None


class LinkUnavailable(RuntimeError):
    pass


def yaw_from_quat(q, order: str) -> float:
    if order == "xyzw":
        x, y, z, w = q
    else:
        w, x, y, z = q
    return math.atan2(2.0 * (w * z + x * y), 1.0 - 2.0 * (y * y + z * z))


def quat_order_for(order: str, real: bool) -> str:
    """Порядок кватерниона для конкретного подключения.

    auto — по типу робота: сим отдаёт xyzw, реальный G1 — wxyz. Если на реальном
    роботе в настройках остался xyzw (наследие сима), берём wxyz и предупреждаем.
    """
    if order in ("", "auto"):
        return "wxyz" if real else "xyzw"
    if real and order == "xyzw":
        log.warning("DDS: на реальном G1 кватернион в порядке wxyz — игнорирую quat_order=xyzw")
        return "wxyz"
    return order


def dds_available() -> tuple[bool, str]:
    try:
        import unitree_sdk2py.core.channel  # noqa: F401
        return True, ""
    except ImportError as e:
        return False, f"нет unitree_sdk2py/cyclonedds ({e}) — поставь их: bash scripts/setup_studio.sh"
    except Exception as e:  # cyclonedds без libddsc и т.п.
        return False, f"DDS не загрузился: {e}"


def _init_factory(domain: int, interface: str | None = None) -> int:
    """Поднять DDS-фабрику один раз на процесс (её нельзя пересоздать с другим domain)."""
    global _factory_domain
    from unitree_sdk2py.core.channel import ChannelFactoryInitialize

    with _factory_lock:
        if _factory_domain is None:
            if interface:
                ChannelFactoryInitialize(domain, interface)
            else:
                ChannelFactoryInitialize(domain)
            _factory_domain = domain
        elif _factory_domain != domain:
            log.warning("DDS уже поднят на domain %s — смена domain вступит после перезапуска приложения",
                        _factory_domain)
    return _factory_domain


def real_setup_notes(cfg) -> list[str]:
    """Что поправить в настройках для реального G1 (для окна, doctor и лога)."""
    d, c = cfg.dds, cfg.camera
    via_bridge = bool(getattr(cfg, "bridge", None) and cfg.bridge.host.strip())
    notes = []
    if not via_bridge:
        if d.domain != 0:
            notes.append("dds.domain = 0 — у настоящего G1 domain 0")
        if not d.interface.strip():
            notes.append("dds.interface — сетевой интерфейс, смотрящий в сеть робота (например wlp2s0)")
    if d.quat_order == "xyzw":
        notes.append("dds.quat_order = auto — реальный G1 отдаёт wxyz")
    if c.enabled and c.host.strip() in ("", "127.0.0.1", "localhost"):
        notes.append(f"camera.host = IP робота (обычно 192.168.123.164), сейчас {c.host}")
    return notes


class SimLink:
    """DDS: команды в rt/run_command/cmd, ориентация из rt/lowstate."""

    heights = True

    def __init__(self, domain: int = 1, interface: str | None = None, quat_order: str = "xyzw"):
        ok, why = dds_available()
        if not ok:
            raise LinkUnavailable(why)
        from unitree_sdk2py.core.channel import ChannelPublisher, ChannelSubscriber
        from unitree_sdk2py.idl.std_msgs.msg.dds_ import String_
        from unitree_sdk2py.idl.unitree_hg.msg.dds_ import LowState_

        self.domain = _init_factory(domain, interface)
        self._String = String_
        self.quat_order = quat_order_for(quat_order, real=False)
        self._yaw: float | None = None
        self._t_state = 0.0
        self._n_state = 0
        self._rate = 0.0
        self._rate_t0 = time.monotonic()
        self._rate_n0 = 0
        self.pub = ChannelPublisher("rt/run_command/cmd", String_)
        self.pub.Init()
        self.sub = ChannelSubscriber("rt/lowstate", LowState_)
        self.sub.Init(self._on_state, 10)

    def _on_state(self, msg) -> None:
        q = list(msg.imu_state.quaternion)
        if any(q):
            self._yaw = yaw_from_quat(q, self.quat_order)
            self._t_state = time.monotonic()
            self._n_state += 1

    # --- состояние ---
    def yaw(self) -> float | None:
        return self._yaw if time.monotonic() - self._t_state < 0.5 else None

    def state_age(self) -> float:
        return time.monotonic() - self._t_state if self._t_state else float("inf")

    def state_rate(self) -> float:
        """Сколько сообщений rt/lowstate в секунду (за последние ~2 с)."""
        now = time.monotonic()
        if now - self._rate_t0 >= 2.0:
            self._rate = (self._n_state - self._rate_n0) / (now - self._rate_t0)
            self._rate_t0, self._rate_n0 = now, self._n_state
        return self._rate if self.state_age() < 1.0 else 0.0

    def send(self, vx: float, vy: float, wz: float, h: float) -> None:
        # Ровно тот формат, что у send_commands_keyboard.py: "[x_vel, y_vel, yaw_vel, height]"
        self.pub.Write(self._String(data=str([round(vx, 3), round(vy, 3), round(wz, 3), round(h, 3)])))

    def stop(self) -> None:
        self.send(0.0, 0.0, 0.0, 0.8)

    def close(self) -> None:
        for obj in (self.pub, self.sub):
            try:
                obj.Close()
            except Exception:
                pass

    @property
    def kind(self) -> str:
        return f"DDS domain {self.domain}"


class RealLink:
    """Настоящий G1: команды через sport/LocoClient, ориентация из rt/lowstate.

    SetVelocity — синхронный RPC, поэтому он шлётся не 100 Гц, а ~5 Гц и только когда
    команда изменилась (или по «сердцебиению»). duration чуть больше периода: если
    приложение/сеть пропали, робот через полсекунды остановится сам.
    """

    RATE_HZ = 5.0
    TIMEOUT_S = 1.0
    MIN_DELTA = 0.02               # м/с и рад/с: меньше — считаем, что команда не изменилась
    heights = False                # высоту корпуса реального G1 меняет пульт Unitree

    def __init__(self, domain: int = 0, interface: str | None = None, quat_order: str = "wxyz"):
        ok, why = dds_available()
        if not ok:
            raise LinkUnavailable(why)
        from unitree_sdk2py.core.channel import ChannelSubscriber
        from unitree_sdk2py.idl.unitree_hg.msg.dds_ import LowState_
        try:
            from unitree_sdk2py.g1.loco.g1_loco_client import LocoClient
        except ImportError as e:
            raise LinkUnavailable(f"в unitree_sdk2py нет G1 LocoClient ({e}) — обнови SDK") from e

        self.domain = _init_factory(domain, interface)
        self.quat_order = quat_order_for(quat_order, real=True)
        self._lock = threading.Lock()
        self._yaw: float | None = None
        self._t_state = 0.0
        self._n_state = 0
        self._rate = 0.0
        self._rate_t0 = time.monotonic()
        self._rate_n0 = 0
        self._last: tuple[float, float, float] | None = None
        self._last_t = 0.0
        self._sent = 0
        self._err = ""
        self._err_t = 0.0

        self.loco = LocoClient()
        self.loco.SetTimeout(self.TIMEOUT_S)
        self.loco.Init()
        self.sub = ChannelSubscriber("rt/lowstate", LowState_)
        self.sub.Init(self._on_state, 10)

    def _on_state(self, msg) -> None:
        q = list(msg.imu_state.quaternion)
        if any(q):
            self._yaw = yaw_from_quat(q, self.quat_order)
            self._t_state = time.monotonic()
            self._n_state += 1

    # --- состояние ---
    def yaw(self) -> float | None:
        return self._yaw if time.monotonic() - self._t_state < 0.5 else None

    def state_age(self) -> float:
        return time.monotonic() - self._t_state if self._t_state else float("inf")

    def state_rate(self) -> float:
        now = time.monotonic()
        if now - self._rate_t0 >= 2.0:
            self._rate = (self._n_state - self._rate_n0) / (now - self._rate_t0)
            self._rate_t0, self._rate_n0 = now, self._n_state
        return self._rate if self.state_age() < 1.0 else 0.0

    # --- команды ---
    def send(self, vx: float, vy: float, wz: float, h: float) -> None:
        # h не используется: высоту корпуса реального G1 меняют пультом Unitree.
        cmd = (float(vx), float(vy), float(wz))
        now = time.monotonic()
        if self._last is not None:
            same = all(abs(a - b) < self.MIN_DELTA for a, b in zip(cmd, self._last, strict=False))
            if same and now - self._last_t < 1.0 / self.RATE_HZ:
                return
        self._set_velocity(*cmd, duration=2.0 / self.RATE_HZ)
        self._last, self._last_t = cmd, now

    def _set_velocity(self, vx: float, vy: float, wz: float, duration: float) -> None:
        with self._lock:
            try:
                code = self.loco.SetVelocity(vx, vy, wz, duration=duration)
            except Exception as e:
                self._error(f"нет связи с роботом: {e}")
                return
            if code not in (0, None):
                self._error(f"LocoClient вернул код {code}")
            else:
                self._sent += 1
                self._err = ""

    def stop(self) -> None:
        """Немедленная остановка (Esc): не ждём плавного торможения."""
        self._set_velocity(0.0, 0.0, 0.0, duration=1.0)
        self._last, self._last_t = (0.0, 0.0, 0.0), time.monotonic()

    def _error(self, text: str) -> None:
        self._err = text
        if time.monotonic() - self._err_t > 5.0:      # не заливаем лог 5 раз в секунду
            log.error("DDS: %s", text)
            self._err_t = time.monotonic()

    def error(self) -> str:
        """Последняя ошибка команд, если она свежая (для «Состояния»)."""
        return self._err if self._err and time.monotonic() - self._err_t < 5.0 else ""

    def close(self) -> None:
        try:
            self.sub.Close()
        except Exception:
            pass

    @property
    def kind(self) -> str:
        return f"G1 по сети (LocoClient, domain {self.domain})"


class DryLink:
    """Без робота: ничего не отправляет, ориентации нет. Для проверки планов и интерфейса."""

    domain = None
    kind = "без робота (dry-run)"
    quat_order = "xyzw"
    heights = True

    def __init__(self, reason: str = ""):
        self.reason = reason
        self.last = (0.0, 0.0, 0.0, 0.8)

    def yaw(self):
        return None

    def state_age(self) -> float:
        return float("inf")

    def state_rate(self) -> float:
        return 0.0

    def send(self, *cmd):
        self.last = cmd

    def stop(self) -> None:
        self.last = (0.0, 0.0, 0.0, 0.8)

    def error(self) -> str:
        return ""

    def close(self) -> None:
        pass
