"""g1-studio doctor — проверка установки: что на месте, что нет и как починить."""
from __future__ import annotations

import ctypes.util
import importlib
import importlib.metadata as md
import platform
import shutil
import subprocess
import sys
import time

from g1_studio import APP_NAME, __version__

OK, WARN, FAIL = "✓", "!", "✗"


class Report:
    def __init__(self):
        self.fails = 0
        self.warns = 0

    def line(self, mark: str, text: str, fix: str = "") -> None:
        if mark == FAIL:
            self.fails += 1
        elif mark == WARN:
            self.warns += 1
        print(f"  {mark} {text}")
        if fix:
            print(f"      → {fix}")


def _ver(dist: str) -> str | None:
    try:
        return md.version(dist)
    except md.PackageNotFoundError:
        return None


def _check_sim(cfg, r: Report) -> None:
    from g1_studio.sim.process import conda_envs, find_conda
    conda = find_conda(cfg.sim.conda)
    r.line(OK if conda else FAIL, f"conda: {conda}" if conda else "conda не найдена",
           "" if conda else "укажи путь в настройках (sim.conda)")
    if conda:
        envs = conda_envs(conda)
        has = cfg.sim.conda_env in envs
        r.line(OK if has else FAIL, f"окружение {cfg.sim.conda_env}: {'есть' if has else 'нет'}",
               "" if has else "bash scripts/install_unitree_sim.sh")
    repo = cfg.sim_repo
    has_repo = (repo / "sim_main.py").is_file()
    r.line(OK if has_repo else FAIL, f"unitree_sim_isaaclab: {repo}",
           "" if has_repo else "bash scripts/install_unitree_sim.sh или поправь sim.repo в настройках")
    if has_repo:
        from g1_studio.sim import scene
        for line in scene.status(repo).describe():
            print(f"    {line}")
    if shutil.which("nvidia-smi"):
        try:
            drv = subprocess.run(["nvidia-smi", "--query-gpu=name,driver_version,memory.total", "--format=csv,noheader"],
                                 capture_output=True, text=True, timeout=10).stdout.strip()
            if not drv or "," not in drv:
                raise RuntimeError("видеокарта не видна")
            ver = int(drv.split(",")[1].strip().split(".")[0])
            r.line(WARN if ver >= 590 else OK, f"GPU: {drv}",
                   "драйвер 59x роняет Isaac Sim 5.1 — bash scripts/switch_nvidia_580.sh" if ver >= 590 else "")
        except Exception as e:
            r.line(WARN, f"nvidia-smi: {e}")
    else:
        r.line(WARN, "nvidia-smi не найден — нет драйвера NVIDIA?")


def _check_real(cfg, r: Report) -> None:
    from g1_studio.core.link import quat_order_for
    from g1_studio.net import interfaces

    d, c = cfg.dds, cfg.camera
    host = cfg.bridge.host.strip()
    if host:
        r.line(OK, f"TCP-мост: {host}:{cfg.bridge.port}",
               "на ПК рядом с роботом должен быть запущен: g1-studio --real bridge")
        r.line(OK, "DDS (domain 0, сеть 192.168.123.x) — на ПК рядом с роботом")
    else:
        ips = interfaces()
        listing = ", ".join(f"{name} ({ip or 'без IPv4'})" for name, ip in ips.items())
        if not d.interface.strip():
            r.line(FAIL, "не указан сетевой интерфейс DDS",
                   "Настройки → Связь (DDS) → Сетевой интерфейс. Есть: " + listing)
        elif d.interface not in ips:
            r.line(FAIL, f"интерфейса {d.interface} нет", "Есть: " + listing)
        else:
            ip = ips[d.interface]
            r.line(OK if ip else WARN, f"интерфейс {d.interface}: {ip or 'без IPv4'}",
                   "" if ip else "подключи кабель/ Wi-Fi к роботу")
            if ip and not ip.startswith("192.168.123."):
                r.line(WARN, f"{d.interface} {ip} — не похоже на сеть G1",
                       "обычно робот 192.168.123.164, ПК — 192.168.123.222/24; "
                       "если робот за Tailscale — укажи --bridge HOST")
        r.line(OK if d.domain == 0 else WARN, f"DDS domain {d.domain}",
               "" if d.domain == 0 else "у настоящего G1 domain 0")
    order = quat_order_for(d.quat_order, real=True)
    r.line(OK, f"порядок кватерниона IMU: {order}")
    if c.enabled:
        if c.host.strip() in ("", "127.0.0.1", "localhost"):
            r.line(WARN, f"камера: {c.host}:{c.port}",
                   "укажи IP робота (обычно 192.168.123.164) — на нём должен работать image server")
        else:
            r.line(OK, f"камера: tcp://{c.host}:{c.port} (image server на роботе)")


def run(cfg) -> int:
    r = Report()
    print(f"{APP_NAME} {__version__} — проверка\n")

    print("Окружение приложения")
    py = sys.version_info
    r.line(OK if py >= (3, 10) else FAIL, f"Python {platform.python_version()} ({sys.executable})",
           "" if py >= (3, 10) else "нужен Python 3.10+")
    try:
        import PySide6
        r.line(OK, f"PySide6 {PySide6.__version__}")
    except ImportError:
        r.line(FAIL, "нет PySide6", "pip install -e .  (или bash scripts/setup_studio.sh)")
    if not ctypes.util.find_library("xcb-cursor"):
        r.line(WARN, "нет libxcb-cursor0 — окно Qt может не открыться под X11",
               "sudo apt install libxcb-cursor0")
    if _ver("opencv-python") and _ver("opencv-python-headless"):
        r.line(WARN, "стоят и opencv-python, и opencv-python-headless — Qt-плагины могут конфликтовать",
               "pip uninstall -y opencv-python && pip install --force-reinstall opencv-python-headless")
    for mod, dist in (("cv2", "opencv-python-headless"), ("zmq", "pyzmq"), ("onnxruntime", "onnxruntime"),
                      ("numpy", "numpy")):
        try:
            m = importlib.import_module(mod)
            r.line(OK, f"{dist} {getattr(m, '__version__', '')}")
        except Exception as e:
            r.line(FAIL, f"{dist}: {e}", f"pip install {dist}")

    from g1_studio.core.link import dds_available
    ok, why = dds_available()
    if ok:
        r.line(OK, f"unitree_sdk2py {_ver('unitree_sdk2py') or ''} + cyclonedds {_ver('cyclonedds') or ''}")
    elif cfg.is_real and cfg.bridge.host.strip():
        r.line(OK, "unitree_sdk2py/cyclonedds не нужны: G1 через TCP-мост")
    else:
        r.line(FAIL, why, "bash scripts/setup_studio.sh")

    from g1_studio.vision.stream import find_model, model_dirs
    m = find_model(cfg.yolo.model)
    r.line(OK if m else WARN, f"модель YOLO: {m}" if m else "модели YOLO нет",
           "" if m else f"положи yolo26s.onnx или yolo26n.onnx в {model_dirs()[1]}")

    print("\nРобот" if cfg.is_real else "\nСим")
    if cfg.is_real:
        _check_real(cfg, r)
    else:
        _check_sim(cfg, r)

    print("\nQwen")
    from g1_studio.core.planner import LLMError, QwenPlanner
    try:
        planner = QwenPlanner.from_config(cfg)
        planner.check()
        r.line(OK, f"{cfg.qwen.model} ({planner.where}) на {cfg.qwen.url}")
    except LLMError as e:
        fix = ""
        if cfg.qwen.backend == "ollama":
            fix = ("curl -fsSL https://ollama.com/install.sh | sh" if not shutil.which("ollama")
                   else f"ollama serve  и  ollama pull {cfg.qwen.model}")
        r.line(FAIL, str(e), fix)

    print("\nПрямо сейчас")
    if cfg.is_real:
        bridge_host = cfg.bridge.host.strip()
        if bridge_host:
            from g1_studio.bridge import BridgeLink
            try:
                link = BridgeLink(bridge_host, cfg.bridge.port)
                r.line(OK, f"мост подключён ({link.kind})")
                t0 = time.monotonic()
                while time.monotonic() - t0 < 3 and link.yaw() is None:
                    time.sleep(0.05)
                y = link.yaw()
                r.line(OK if y is not None else WARN,
                       f"rt/lowstate идёт через мост, курс {y * 57.3:+.0f}°" if y is not None
                       else "через мост нет rt/lowstate: робот включён и в сети на ПК у робота?")
                link.close()
            except Exception as e:
                r.line(FAIL, f"мост {bridge_host}:{cfg.bridge.port}: {e}",
                       "на ПК рядом с роботом запусти: g1-studio --real bridge")
        elif ok:
            from g1_studio.core.link import RealLink
            try:
                link = RealLink(cfg.dds.domain, cfg.dds.interface or None, cfg.dds.quat_order)
                r.line(OK, f"LocoClient подключён ({link.kind})")
                t0 = time.monotonic()
                while time.monotonic() - t0 < 3 and link.yaw() is None:
                    time.sleep(0.05)
                y = link.yaw()
                r.line(OK if y is not None else WARN,
                       f"rt/lowstate идёт, курс {y * 57.3:+.0f}°" if y is not None
                       else "rt/lowstate нет: робот включён и в сети? проверь domain 0 и интерфейс")
                link.close()
            except Exception as e:
                r.line(FAIL, f"реальный G1: {e}", "проверь сеть, domain 0 и интерфейс")
    else:
        from g1_studio.sim.process import find_external_sim
        ext = find_external_sim()
        print(f"    sim_main.py: {'запущен, pid ' + str(ext) if ext else 'не запущен'}")
        if ok:
            from g1_studio.core.link import SimLink
            link = SimLink(cfg.dds.domain, cfg.dds.interface or None, cfg.dds.quat_order)
            t0 = time.monotonic()
            while time.monotonic() - t0 < 2 and link.yaw() is None:
                time.sleep(0.05)
            y = link.yaw()
            link.close()
            r.line(OK if y is not None else WARN,
                   f"rt/lowstate идёт, курс {y * 57.3:+.0f}°" if y is not None else "rt/lowstate нет (сим не запущен?)")
    try:
        if not cfg.camera.enabled:
            print("    камера выключена в настройках")
        else:
            from g1_studio.vision.stream import CameraStream
            cam = CameraStream(cfg.camera.host, cfg.camera.port)
            t0 = time.monotonic()
            while time.monotonic() - t0 < 2 and not cam.alive():
                time.sleep(0.05)
            alive = cam.alive()
            cam.close()
            r.line(OK if alive else WARN, f"кадры с {cam.address}" + ("" if alive else
                   ": нет (сим — с --enable_cameras, реальный G1 — image server на роботе?)"))
    except Exception as e:
        r.line(WARN, f"камера: {e}")

    print(f"\nИтого: ошибок {r.fails}, предупреждений {r.warns}. Настройки: {cfg.path}")
    return 1 if r.fails else 0
