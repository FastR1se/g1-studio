import math
import socket
import threading
import time

import pytest

from g1_studio import bridge
from g1_studio.bridge import BridgeLink, BridgeServer
from g1_studio.config import Config
from g1_studio.core.link import LinkUnavailable, real_setup_notes


def wait_for(cond, timeout=3.0):
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        if cond():
            return True
        time.sleep(0.02)
    return False


class FakeLink:
    kind = "G1 (fake)"

    def __init__(self, yaw=0.0):
        self._lock = threading.Lock()
        self.sent = []
        self.stopped = 0
        self._yaw = yaw
        self._age = 0.01
        self._rate = 100.0
        self._err = ""

    def yaw(self):
        return self._yaw

    def state_age(self):
        return self._age

    def state_rate(self):
        return self._rate

    def send(self, vx, vy, wz, h):
        with self._lock:
            self.sent.append((vx, vy, wz, h))

    def stop(self):
        with self._lock:
            self.stopped += 1

    def error(self):
        return self._err


@pytest.fixture
def srv():
    fake = FakeLink()
    server = BridgeServer(fake, "127.0.0.1", 0)
    server.start()
    yield fake, server
    server.close()


def test_bridge_state_and_commands(srv):
    fake, server = srv
    link = BridgeLink("127.0.0.1", server.port)
    try:
        assert wait_for(lambda: link.yaw() is not None)
        assert link.yaw() == pytest.approx(0.0)
        assert link.state_age() < 1.0
        assert link.state_rate() == pytest.approx(100.0, abs=1.0)
        assert "TCP-мост" in link.kind

        link.RATE_HZ = 0.5                        # период 2 с — проверка троттлинга без гонок
        cmd_ops = []
        orig_write = link._write

        def spy(payload):
            if payload.get("op") == "cmd":
                cmd_ops.append(payload)
            return orig_write(payload)

        link._write = spy
        link.send(0.5, 0.0, 0.1, 0.8)
        assert wait_for(lambda: len(cmd_ops) == 1)
        assert wait_for(lambda: any(c[:3] == (0.5, 0.0, 0.1) for c in fake.sent))
        link.send(0.5, 0.0, 0.1, 0.8)            # та же команда — троттлинг
        time.sleep(0.05)
        assert len(cmd_ops) == 1

        link.stop()
        assert wait_for(lambda: fake.stopped >= 1)
    finally:
        link.close()


def test_bridge_rejects_second_client(srv):
    _fake, server = srv
    link = BridgeLink("127.0.0.1", server.port)
    try:
        with pytest.raises(LinkUnavailable, match="занят"):
            BridgeLink("127.0.0.1", server.port)
    finally:
        link.close()


def test_bridge_clamps_speeds(srv):
    fake, server = srv
    link = BridgeLink("127.0.0.1", server.port)
    try:
        link.send(10.0, -10.0, 100.0, 0.8)
        assert wait_for(lambda: any(
            c == pytest.approx((1.0, -0.5, math.pi / 2, 0.8)) for c in fake.sent))
    finally:
        link.close()


def test_bridge_watchdog_stops_without_commands(srv, monkeypatch):
    monkeypatch.setattr(bridge, "CMD_TIMEOUT", 0.15)
    fake, server = srv
    link = BridgeLink("127.0.0.1", server.port)
    try:
        assert wait_for(lambda: link.yaw() is not None)
        link.send(0.4, 0.0, 0.0, 0.8)
        assert wait_for(lambda: any(c[:3] == (0.4, 0.0, 0.0) for c in fake.sent))
        assert wait_for(lambda: fake.stopped >= 1, timeout=2.0)
    finally:
        link.close()


def test_bridge_disconnect_stops_robot(srv):
    fake, server = srv
    link = BridgeLink("127.0.0.1", server.port)
    try:
        assert wait_for(lambda: link.yaw() is not None)
        link.send(0.4, 0.0, 0.0, 0.8)
        assert wait_for(lambda: any(c[:3] == (0.4, 0.0, 0.0) for c in fake.sent))
        sock = link._sock
        sock.shutdown(socket.SHUT_RDWR)
        sock.close()
        assert wait_for(lambda: fake.stopped >= 1)
    finally:
        link.close()


def test_bridge_client_reconnects():
    fake = FakeLink()
    server = BridgeServer(fake, "127.0.0.1", 0)
    server.start()
    port = server.port
    link = BridgeLink("127.0.0.1", port)
    server2 = None
    try:
        assert wait_for(lambda: link.yaw() is not None)
        server.close()
        assert wait_for(lambda: link.error() != "")
        fake2 = FakeLink(yaw=1.0)
        server2 = BridgeServer(fake2, "127.0.0.1", port)
        server2.start()
        assert wait_for(lambda: link.yaw() is not None and link.yaw() == pytest.approx(1.0), timeout=5.0)
        assert link.error() == ""
    finally:
        link.close()
        if server2 is not None:
            server2.close()
        server.close()


def test_bridge_bad_frames_are_ignored(srv):
    _fake, server = srv
    sock = socket.create_connection(("127.0.0.1", server.port), timeout=2)
    try:
        f = sock.makefile("rb")
        hello = f.readline()
        assert b'"op": "hello"' in hello or b'"op":"hello"' in hello
        sock.sendall(b"not json\n[]\n{\"op\":\"cmd\",\"vx\":\"oops\"}\n")
        sock.sendall(b'{"op":"ping"}\n')
    finally:
        sock.close()


def test_bridge_config_roundtrip(tmp_path):
    cfg = Config(path=tmp_path / "c.toml")
    cfg.bridge.host, cfg.bridge.port = "100.64.0.5", 6000
    cfg.save()
    again = Config.load(cfg.path)
    assert again.bridge.host == "100.64.0.5" and again.bridge.port == 6000


def test_real_setup_notes_with_bridge():
    cfg = Config()
    cfg.robot.mode = "real"
    cfg.bridge.host = "100.64.0.5"
    cfg.camera.host = "192.168.123.164"
    assert real_setup_notes(cfg) == []                 # domain/interface нужны только для прямого DDS


def test_cli_bridge_override(capsys):
    from g1_studio import cli
    rc = cli.main(["--real", "--bridge", "100.64.0.5:6000", "config", "--show"])
    out = capsys.readouterr().out
    assert rc == 0
    assert 'mode = "real"' in out
    assert 'host = "100.64.0.5"' in out and "port = 6000" in out
    # --bridge без --real тоже включает режим реального робота
    rc = cli.main(["--bridge", "100.64.0.6", "config", "--show"])
    out = capsys.readouterr().out
    assert rc == 0
    assert 'mode = "real"' in out and 'host = "100.64.0.6"' in out and "port = 55556" in out


def test_cli_bridge_server_implies_real(monkeypatch):
    calls = {}

    def fake_serve(cfg, listen, port):
        calls.update(cfg=cfg, listen=listen, port=port)
        return 0

    monkeypatch.setattr("g1_studio.bridge.serve", fake_serve)
    from g1_studio import cli
    assert cli.main(["bridge"]) == 0
    cfg = calls["cfg"]
    assert cfg.robot.mode == "real" and cfg.dds.domain == 0
    assert calls["listen"] is None and calls["port"] is None


def test_studio_uses_bridge_link(monkeypatch):
    from g1_studio.core.studio import Studio

    class FakeBridge:
        kind, quat_order, domain, heights = "fake bridge", "wxyz", None, False

        def __init__(self, host, port):
            self.args = (host, port)

        def yaw(self):
            return 0.0

        def state_age(self):
            return 0.0

        def state_rate(self):
            return 50.0

        def send(self, *cmd):
            pass

        def stop(self):
            pass

        def close(self):
            pass

        def error(self):
            return ""

    monkeypatch.setattr("g1_studio.core.studio.BridgeLink", FakeBridge)
    cfg = Config()
    cfg.robot.mode = "real"
    cfg.bridge.host = "100.64.0.5"
    cfg.bridge.port = 6000
    cfg.camera.enabled = False
    s = Studio(cfg)
    s.start()
    try:
        assert isinstance(s.link, FakeBridge)
        assert s.link.args == ("100.64.0.5", 6000)
        assert s.controller.link is s.link
        assert s.controller.heights is False and s.controller.sim_speed == 1.0
    finally:
        s.shutdown()


def test_doctor_bridge_lines(capsys):
    from g1_studio.doctor import Report, _check_real
    cfg = Config()
    cfg.robot.mode = "real"
    cfg.bridge.host = "100.64.0.5"
    cfg.camera.enabled = False
    r = Report()
    _check_real(cfg, r)
    out = capsys.readouterr().out
    assert "TCP-мост: 100.64.0.5:55556" in out
    assert "интерфейс" not in out
    assert r.fails == 0
