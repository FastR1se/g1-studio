import math
import threading

import pytest

from g1_studio.config import Config
from g1_studio.core.link import RealLink, quat_order_for, yaw_from_quat


def test_yaw_order():
    yaw = math.radians(90)
    w, z = math.cos(yaw / 2), math.sin(yaw / 2)
    assert yaw_from_quat([w, 0, 0, z], "wxyz") == pytest.approx(yaw)
    assert yaw_from_quat([0, 0, z, w], "xyzw") == pytest.approx(yaw)


def test_quat_order_auto_and_guard(caplog):
    assert quat_order_for("auto", real=False) == "xyzw"
    assert quat_order_for("auto", real=True) == "wxyz"
    assert quat_order_for("xyzw", real=True) == "wxyz"       # наследие сим-настроек
    assert "wxyz" in caplog.text


class FakeLoco:
    def __init__(self, code=0, error=None):
        self.calls = []
        self.code = code
        self.error = error

    def SetVelocity(self, vx, vy, wz, duration=1.0):
        if self.error:
            raise self.error
        self.calls.append((vx, vy, wz, duration))
        return self.code


def fake_real(loco=None):
    """RealLink без DDS: только логика отправки команд."""
    link = object.__new__(RealLink)
    link.RATE_HZ, link.MIN_DELTA = 5.0, 0.02
    link._lock = threading.Lock()
    link._last, link._last_t = None, 0.0
    link._sent, link._err, link._err_t = 0, "", 0.0
    link.loco = loco or FakeLoco()
    return link


def test_real_link_sends_at_limited_rate():
    link = fake_real()
    link.send(0.5, 0.0, 0.0, 0.8)
    link.send(0.5, 0.0, 0.0, 0.8)                 # та же команда — не дёргаем RPC
    assert len(link.loco.calls) == 1
    assert link.loco.calls[0][:3] == (0.5, 0.0, 0.0)
    assert link.loco.calls[0][3] == pytest.approx(0.4)     # команда живёт 0.4 с: пропала связь — стоп
    link.send(0.0, 0.0, 0.0, 0.8)                 # изменилась — отправляем сразу
    assert len(link.loco.calls) == 2


def test_real_link_heartbeat():
    link = fake_real()
    link.send(0.3, 0.0, 0.0, 0.8)
    link._last_t -= 1.0                            # как будто прошёл период
    link.send(0.3, 0.0, 0.0, 0.8)
    assert len(link.loco.calls) == 2


def test_real_link_stop_and_errors():
    link = fake_real()
    link.stop()
    assert link.loco.calls[-1][:3] == (0.0, 0.0, 0.0)
    assert link.error() == ""

    bad = fake_real(FakeLoco(error=RuntimeError("timeout")))
    bad.send(0.2, 0.0, 0.0, 0.8)                   # не должно бросить в поток 100 Гц
    assert "timeout" in bad.error()


def test_studio_uses_real_link(monkeypatch):
    from g1_studio.core.studio import Studio
    from g1_studio.sim.process import SimError

    class FakeReal:
        kind, quat_order, domain, heights = "fake G1", "wxyz", 0, False

        def __init__(self, domain, interface, order):
            self.args = (domain, interface, order)

        def yaw(self):
            return 0.0

        def state_age(self):
            return 0.0

        def state_rate(self):
            return 100.0

        def send(self, *cmd):
            pass

        def stop(self):
            pass

        def close(self):
            pass

        def error(self):
            return ""

    monkeypatch.setattr("g1_studio.core.studio.RealLink", FakeReal)
    cfg = Config()
    cfg.robot.mode = "real"
    cfg.camera.enabled = False
    s = Studio(cfg)
    s.start()
    try:
        assert isinstance(s.link, FakeReal)
        assert s.controller.link is s.link and s.controller.sim_speed == 1.0
        assert s.controller.heights is False
        with pytest.raises(SimError, match="реального робота"):
            s.start_sim()
    finally:
        s.shutdown()


def test_interfaces_include_loopback():
    from g1_studio.net import interfaces
    assert "lo" in interfaces()


def test_studio_real_failure_keeps_real_mode(monkeypatch):
    """Если DDS до робота не поднялся, окно остаётся в режиме real и не предлагает сим."""
    from g1_studio.core.link import LinkUnavailable
    from g1_studio.core.studio import Studio
    from g1_studio.sim.process import SimError

    def unavailable(*args, **kwargs):
        raise LinkUnavailable("нет сети")

    monkeypatch.setattr("g1_studio.core.studio.RealLink", unavailable)
    cfg = Config()
    cfg.robot.mode = "real"
    cfg.camera.enabled = False
    s = Studio(cfg)
    s.start()
    try:
        assert s.status()["real"] is True
        with pytest.raises(SimError, match="реального робота"):
            s.start_sim()
    finally:
        s.shutdown()
