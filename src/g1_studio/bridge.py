"""TCP-мост к настоящему G1 — чтобы работать с ноутбука через Tailscale.

Почему мост, а не DDS напрямую: CycloneDDS использует UDP-мультикаст для поиска
участников, а Tailscale — это L3 VPN, который мультикаст не переносит. Даже
unicast-пиры не спасают: DDS записывает в discovery-пакеты локальные IP-локаторы
участников, а робот за NAT удалённого ПК до них не достучится.

Поэтому на ПК рядом с роботом (в сети 192.168.123.0/24) запускается сервер:

    g1-studio --real bridge

Он держит обычный DDS до G1 (LocoClient + rt/lowstate) и отдаёт его по TCP.
На ноутбуке:

    g1-studio --real --bridge 100.x.y.z

Протокол: строки JSON через \\n, порт по умолчанию 55556.

  сервер -> клиент: {"op":"hello","protocol":1,"kind":"..."}
                    {"op":"state","yaw":0.1|null,"age":0.02,"rate":100.0,"error":""}
                    {"op":"error","error":"..."}
  клиент -> сервер: {"op":"cmd","vx":..,"vy":..,"wz":..}
                    {"op":"stop"}
                    {"op":"ping"}

Безопасность:
  * сервер шлёт роботу команды с duration 0.4 с — пропала сеть, робот встал сам;
  * если от клиента нет команд 0.5 с, сервер сам отправляет нулевую скорость;
  * обрыв соединения или выход сервера тоже останавливает робота;
  * одновременно обслуживается один клиент — два пульта не будут спорить;
  * скорости на сервере ещё раз ограничиваются безопасными пределами.
"""
from __future__ import annotations

import json
import logging
import math
import socket
import threading
import time

from g1_studio.core.link import LinkUnavailable

log = logging.getLogger("g1studio.bridge")

PROTOCOL = 1
DEFAULT_PORT = 55556
CMD_TIMEOUT = 0.5          # нет команд от клиента — стоп
ALIVE_TIMEOUT = 2.0        # нет вообще никаких сообщений (даже ping) — отключаем
STATE_PERIOD = 0.05        # 20 Гц состояние клиенту
PING_PERIOD = 0.25         # клиент пингует мост, чтобы тот не считал его мёртвым
RECONNECT_TIMEOUT = 1.0

# Те же пределы, что у планировщика и контроллера (planner.py):
MAX_VX_FWD = 1.0
MAX_VX_BACK = 0.6
MAX_VY = 0.5
MAX_WZ = math.radians(90.0)


def _clamp(v: float, lo: float, hi: float) -> float:
    return lo if v < lo else hi if v > hi else v


def _number(v) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    v = float(v)
    return v if math.isfinite(v) else None


def _json_line(payload: dict) -> bytes:
    return (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")


def _read_line_sock(sock: socket.socket) -> str:
    """Прочитать одну JSON-строку рукопожатия (байт за байтом — остальное останется в сокете)."""
    data = b""
    while len(data) < 65536:
        chunk = sock.recv(1)
        if not chunk:
            break
        data += chunk
        if chunk == b"\n":
            break
    if not data:
        raise OSError("соединение закрыто")
    return data.decode("utf-8", errors="replace").strip()


# ============================================================================
# Сервер (запускается на ПК рядом с роботом)
# ============================================================================
class BridgeServer:
    """Отдаёт один RealLink (или совместимый объект) по TCP одному клиенту."""

    def __init__(self, link, listen: str = "0.0.0.0", port: int = DEFAULT_PORT):
        self.link = link
        self.listen = listen
        self.port = int(port)
        self._sock: socket.socket | None = None
        self._stop = threading.Event()
        self._client: socket.socket | None = None
        self._client_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._cmd_lock = threading.Lock()
        self._target = [0.0, 0.0, 0.0]
        self._last_cmd_t = 0.0
        self._last_msg_t = 0.0
        self._force_stop = False
        self._threads: list[threading.Thread] = []
        self._bound = threading.Event()

    # --- запуск / остановка ---
    def start(self) -> None:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((self.listen, self.port))
            s.listen(4)
            s.settimeout(0.5)
        except OSError:
            s.close()
            raise
        self._sock = s
        self.port = s.getsockname()[1]
        for fn, name in ((self._accept_loop, "bridge-accept"), (self._control_loop, "bridge-control"),
                         (self._state_loop, "bridge-state")):
            t = threading.Thread(target=fn, name=name, daemon=True)
            t.start()
            self._threads.append(t)
        self._bound.set()

    def close(self) -> None:
        self._stop.set()
        self._bound.set()
        s = self._sock
        self._sock = None
        if s is not None:
            try:
                s.close()
            except OSError:
                pass
        with self._client_lock:
            conn, self._client = self._client, None
        if conn is not None:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                conn.close()
            except OSError:
                pass
        for t in self._threads:
            if t is not threading.current_thread():
                t.join(timeout=2.0)
        self._safe_stop()

    # --- соединение с клиентом ---
    def _raw_send(self, conn: socket.socket, payload: dict) -> bool:
        try:
            conn.sendall(_json_line(payload))
            return True
        except OSError:
            return False

    def _send_json(self, conn: socket.socket, payload: dict) -> bool:
        with self._write_lock:
            if self._client is not conn:
                return False
            return self._raw_send(conn, payload)

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            sock = self._sock
            if sock is None:
                break
            try:
                conn, addr = sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            try:
                conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                conn.settimeout(0.5)
            except OSError:
                conn.close()
                continue
            # Рукопожатие отправляем до публикации клиента, чтобы поток состояния
            # не прислал state раньше hello.
            hello = {"op": "hello", "protocol": PROTOCOL, "kind": str(getattr(self.link, "kind", "G1"))}
            with self._client_lock:
                busy = self._client is not None
            if busy:
                self._raw_send(conn, {"op": "error", "error": "мост уже занят другим клиентом"})
                conn.close()
                log.warning("мост: отклонён клиент %s:%s — уже подключён другой", *addr)
                continue
            if not self._raw_send(conn, hello):
                conn.close()
                continue
            with self._client_lock:
                self._client = conn
            with self._cmd_lock:
                self._target = [0.0, 0.0, 0.0]
                self._last_cmd_t = 0.0
                self._last_msg_t = time.monotonic()
                self._force_stop = False
            log.info("мост: клиент %s:%s подключился", *addr)
            t = threading.Thread(target=self._client_loop, args=(conn, addr), name="bridge-client", daemon=True)
            t.start()
            self._threads.append(t)

    def _client_loop(self, conn: socket.socket, addr) -> None:
        buf = b""
        try:
            while not self._stop.is_set():
                try:
                    chunk = conn.recv(4096)
                except TimeoutError:
                    if time.monotonic() - self._last_msg_t > ALIVE_TIMEOUT:
                        log.warning("мост: клиент %s:%s молчит — отключаю", *addr)
                        break
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                buf += chunk
                if len(buf) > 65536:                  # мусор вместо протокола
                    break
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    if not line.strip():
                        continue
                    self._handle_message(conn, line)
        finally:
            self._drop_client(conn, addr)

    def _drop_client(self, conn: socket.socket, addr=None) -> None:
        with self._client_lock:
            mine = self._client is conn
            if mine:
                self._client = None
        if not mine:
            return
        try:
            conn.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            conn.close()
        except OSError:
            pass
        with self._cmd_lock:
            self._target = [0.0, 0.0, 0.0]
        log.info("мост: клиент %s%s отключился", f"{addr[0]}:{addr[1]} " if addr else "", "— робот остановлен")

    def _handle_message(self, conn: socket.socket, line: bytes) -> None:
        try:
            msg = json.loads(line.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return
        if not isinstance(msg, dict):
            return
        op = msg.get("op")
        now = time.monotonic()
        self._last_msg_t = now
        if op == "ping":
            return
        if op == "stop":
            with self._cmd_lock:
                self._target = [0.0, 0.0, 0.0]
                self._last_cmd_t = now
                self._force_stop = True
            return
        if op == "cmd":
            vx, vy, wz = _number(msg.get("vx")), _number(msg.get("vy")), _number(msg.get("wz"))
            if vx is None or vy is None or wz is None:
                with self._cmd_lock:
                    self._target = [0.0, 0.0, 0.0]
                    self._last_cmd_t = now
                    self._force_stop = True
                return
            with self._cmd_lock:
                self._target = [
                    _clamp(vx, -MAX_VX_BACK, MAX_VX_FWD),
                    _clamp(vy, -MAX_VY, MAX_VY),
                    _clamp(wz, -MAX_WZ, MAX_WZ),
                ]
                self._last_cmd_t = now

    # --- робот ---
    def _safe_stop(self) -> None:
        try:
            self.link.stop()
        except Exception as e:
            log.error("мост: не удалось остановить робота: %s", e)

    def _control_loop(self) -> None:
        """Единственный поток, который шлёт команды роботу (кроме финального stop)."""
        stopped = True
        while not self._stop.is_set():
            now = time.monotonic()
            with self._cmd_lock:
                conn = self._client
                target = tuple(self._target)
                force = self._force_stop
                self._force_stop = False
                last_cmd = self._last_cmd_t
            stale = conn is None or force or (now - last_cmd > CMD_TIMEOUT)
            if stale:
                if not stopped or force:
                    self._safe_stop()
                    stopped = True
            else:
                stopped = False
                try:
                    self.link.send(target[0], target[1], target[2], 0.8)
                except Exception as e:
                    log.error("мост: не отправилась команда: %s", e)
            self._stop.wait(0.02)

    def _state_loop(self) -> None:
        while not self._stop.is_set():
            with self._client_lock:
                conn = self._client
            if conn is not None:
                yaw = self.link.yaw()
                age = self.link.state_age()
                payload = {
                    "op": "state",
                    "yaw": yaw,
                    "age": None if not math.isfinite(age) else round(age, 3),
                    "rate": round(float(self.link.state_rate()), 1),
                    "error": self.link.error() if hasattr(self.link, "error") else "",
                }
                if not self._send_json(conn, payload):
                    self._drop_client(conn)
            self._stop.wait(STATE_PERIOD)


def serve(cfg, listen: str | None = None, port: int | None = None) -> int:
    """Точка входа `g1-studio --real bridge`: локальный DDS до G1 + TCP-мост."""
    from g1_studio import APP_NAME
    from g1_studio.core.link import RealLink, real_setup_notes
    from g1_studio.net import interfaces

    listen = listen or "0.0.0.0"
    port = int(port if port is not None else cfg.bridge.port)
    print(f"{APP_NAME} — TCP-мост к настоящему G1")
    for note in real_setup_notes(cfg):
        print(f"  ! предупреждение: {note}")
    try:
        link = RealLink(cfg.dds.domain, cfg.dds.interface or None, cfg.dds.quat_order)
    except Exception as e:
        print(f"✗ Не подключился к G1 по DDS: {e}")
        return 1
    print(f"  DDS: {link.kind}, интерфейс {cfg.dds.interface or 'по умолчанию'}")
    srv = BridgeServer(link, listen, port)
    try:
        srv.start()
    except OSError as e:
        print(f"✗ Не открыл порт {listen}:{port}: {e}")
        link.close()
        return 1

    ips = interfaces()
    candidates = [ip for name, ip in ips.items() if ip and not ip.startswith("127.")]
    tail = ips.get("tailscale0")
    ordered = ([tail] if tail else []) + [ip for ip in candidates if ip != tail]
    print(f"  слушаю: {listen}:{srv.port}")
    if ordered:
        print("  адреса для ноутбука (Tailscale / локальная сеть):")
        for ip in ordered:
            print(f"    {ip}:{srv.port}")
        example = ordered[0]
    else:
        example = f"<IP-удалённого-ПК>:{srv.port}"
    print(f"  на ноутбуке: g1-studio --real --bridge {example}")
    print("  Ctrl+C — остановить мост и робота.\n", flush=True)

    stop_evt = threading.Event()
    try:
        import signal

        def _stop(*_a):
            stop_evt.set()

        signal.signal(signal.SIGTERM, _stop)
    except (ImportError, ValueError, OSError):
        pass
    try:
        while not stop_evt.wait(0.5):
            pass
    except KeyboardInterrupt:
        pass
    finally:
        print("\nОстанавливаю мост и робота…")
        srv.close()
        try:
            link.close()
        except Exception:
            pass
    return 0


# ============================================================================
# Клиент (используется G1 Studio на ноутбуке)
# ============================================================================
class BridgeLink:
    """Связь с реальным G1 через TCP-мост. Интерфейс как у RealLink.

    Если соединение с мостом пропало, клиент сам переподключается в фоне;
    пока связи нет, команды не отправляются (робот на сервере уже остановлен).
    """

    RATE_HZ = 5.0
    MIN_DELTA = 0.02
    heights = False
    quat_order = "wxyz"
    domain = None

    def __init__(self, host: str, port: int = DEFAULT_PORT, timeout: float = 2.0):
        self.host = host.strip()
        self.port = int(port)
        self._lock = threading.Lock()            # троттлинг команд
        self._send_lock = threading.Lock()       # запись в сокет
        self._conn_lock = threading.Lock()       # смена сокета
        self._state_lock = threading.Lock()      # состояние от сервера
        self._alive = True
        self._stop_evt = threading.Event()
        self._sock: socket.socket | None = None
        self._connected = False
        self._last: tuple[float, float, float] | None = None
        self._last_t = 0.0
        self._sent = 0
        self._yaw: float | None = None
        self._yaw_t = 0.0
        self._age = float("inf")
        self._age_t = 0.0
        self._rate = 0.0
        self._conn_err = ""
        self._conn_err_t = 0.0
        self._err_log_t = 0.0
        self._link_err = ""
        self._remote_kind = ""

        sock, hello = self._open(timeout)
        self._install(sock, hello)
        self._reader = threading.Thread(target=self._reader_loop, name="bridge-read", daemon=True)
        self._pinger = threading.Thread(target=self._ping_loop, name="bridge-ping", daemon=True)
        self._reader.start()
        self._pinger.start()

    # --- соединение ---
    def _open(self, timeout: float) -> tuple[socket.socket, dict]:
        try:
            sock = socket.create_connection((self.host, self.port), timeout=timeout)
        except OSError as e:
            raise LinkUnavailable(
                f"нет TCP-моста {self.host}:{self.port} ({e}) — на ПК рядом с роботом запусти: "
                "g1-studio --real bridge") from e
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sock.settimeout(timeout)
            line = _read_line_sock(sock)
            msg = json.loads(line)
        except TimeoutError as e:
            sock.close()
            raise LinkUnavailable(f"мост {self.host}:{self.port} не ответил за {timeout:g} с") from e
        except (OSError, ValueError) as e:
            sock.close()
            raise LinkUnavailable(f"{self.host}:{self.port} — не TCP-мост G1 Studio ({e})") from e
        if not isinstance(msg, dict) or msg.get("op") != "hello":
            if isinstance(msg, dict) and msg.get("op") == "error":
                err = str(msg.get("error") or "мост отклонил подключение")
            else:
                err = "на этом порту не TCP-мост G1 Studio"
            sock.close()
            raise LinkUnavailable(f"{self.host}:{self.port}: {err}")
        if msg.get("protocol") != PROTOCOL:
            sock.close()
            raise LinkUnavailable(
                f"мост {self.host}:{self.port} говорит на протоколе {msg.get('protocol')}, "
                f"а приложение ждёт {PROTOCOL} — обнови G1 Studio на обоих ПК")
        sock.settimeout(0.5)
        return sock, msg

    def _install(self, sock: socket.socket, hello: dict) -> None:
        with self._conn_lock:
            self._sock = sock
            self._connected = True
        self._remote_kind = str(hello.get("kind") or "G1")
        self._conn_err = ""
        with self._state_lock:
            self._link_err = ""

    def _disconnect(self, sock: socket.socket | None, reason: str, quiet: bool = False) -> None:
        if sock is None:
            return
        with self._conn_lock:
            mine = self._sock is sock
            if mine:
                self._sock = None
                self._connected = False
        if not mine:
            return
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass
        if not quiet and reason:
            self._set_conn_error(reason)

    def _set_conn_error(self, text: str) -> None:
        self._conn_err = text
        self._conn_err_t = time.monotonic()
        if text and time.monotonic() - self._err_log_t > 5.0:
            log.warning("G1 мост: %s", text)
            self._err_log_t = time.monotonic()

    def _write(self, payload: dict) -> bool:
        data = _json_line(payload)
        with self._send_lock:
            sock = self._sock
            if sock is None or not self._connected:
                return False
            try:
                sock.sendall(data)
                self._sent += 1
                return True
            except OSError as e:
                err = e
        self._disconnect(sock, f"нет связи с мостом ({err})")
        return False

    # --- фоновые потоки ---
    def _reader_loop(self) -> None:
        buf = b""
        while self._alive:
            with self._conn_lock:
                sock = self._sock
            if sock is None:
                try:
                    new_sock, hello = self._open(RECONNECT_TIMEOUT)
                except LinkUnavailable as e:
                    self._set_conn_error(str(e))
                    self._stop_evt.wait(0.5)
                    continue
                if not self._alive:                    # close() успел во время переподключения
                    try:
                        new_sock.close()
                    except OSError:
                        pass
                    break
                self._install(new_sock, hello)
                buf = b""
                log.info("G1 мост: соединение восстановлено (%s:%s)", self.host, self.port)
                continue
            try:
                chunk = sock.recv(4096)
            except TimeoutError:
                continue
            except OSError as e:
                self._disconnect(sock, f"мост отключился ({e})")
                self._stop_evt.wait(0.5)
                continue
            if not chunk:
                self._disconnect(sock, "мост закрыл соединение")
                self._stop_evt.wait(0.5)
                continue
            buf += chunk
            if len(buf) > 262144:
                buf = b""
                continue
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                if line.strip():
                    self._on_line(line)

    def _ping_loop(self) -> None:
        while not self._stop_evt.is_set():
            if self._connected:
                self._write({"op": "ping"})
            self._stop_evt.wait(PING_PERIOD)

    def _on_line(self, line: bytes) -> None:
        try:
            msg = json.loads(line.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return
        if not isinstance(msg, dict):
            return
        op = msg.get("op")
        if op == "error":
            self._set_conn_error(str(msg.get("error") or "ошибка моста"))
            return
        if op != "state":
            return
        now = time.monotonic()
        yaw = _number(msg.get("yaw"))
        age = _number(msg.get("age"))
        rate = _number(msg.get("rate"))
        with self._state_lock:
            self._yaw = yaw
            if yaw is not None:
                self._yaw_t = now
            self._age = float("inf") if age is None else max(0.0, age)
            self._age_t = now
            self._rate = rate or 0.0
            self._link_err = str(msg.get("error") or "")

    # --- состояние (как у RealLink) ---
    def yaw(self) -> float | None:
        with self._state_lock:
            if self._yaw is None or time.monotonic() - self._yaw_t >= 0.5:
                return None
            return self._yaw

    def state_age(self) -> float:
        with self._state_lock:
            if self._age_t == 0.0:
                return float("inf")
            return self._age + (time.monotonic() - self._age_t)

    def state_rate(self) -> float:
        with self._state_lock:
            rate = self._rate
        return rate if self.state_age() < 1.0 else 0.0

    def error(self) -> str:
        with self._state_lock:
            if self._link_err:
                return self._link_err
        if self._conn_err and time.monotonic() - self._conn_err_t < 5.0:
            return self._conn_err
        return ""

    # --- команды ---
    def send(self, vx: float, vy: float, wz: float, h: float) -> None:
        # h не используется: высоту корпуса реального G1 меняют пультом Unitree.
        cmd = (float(vx), float(vy), float(wz))
        now = time.monotonic()
        with self._lock:
            if self._last is not None:
                same = all(abs(a - b) < self.MIN_DELTA for a, b in zip(cmd, self._last, strict=False))
                if same and now - self._last_t < 1.0 / self.RATE_HZ:
                    return
            self._last, self._last_t = cmd, now
        self._write({"op": "cmd", "vx": cmd[0], "vy": cmd[1], "wz": cmd[2]})

    def stop(self) -> None:
        """Немедленная остановка: сразу шлём stop, не дожидаясь цикла 100 Гц."""
        with self._lock:
            self._last, self._last_t = (0.0, 0.0, 0.0), time.monotonic()
        self._write({"op": "stop"})

    def close(self) -> None:
        self._alive = False
        self._stop_evt.set()
        sock = self._sock
        if sock is not None:
            try:
                with self._send_lock:
                    sock.sendall(_json_line({"op": "stop"}))
            except OSError:
                pass
        self._disconnect(sock, "", quiet=True)
        for t in (getattr(self, "_reader", None), getattr(self, "_pinger", None)):
            if t is not None and t is not threading.current_thread():
                t.join(timeout=2.0)
        self._disconnect(self._sock, "", quiet=True)

    @property
    def kind(self) -> str:
        return f"G1 через TCP-мост {self.host}:{self.port}"
