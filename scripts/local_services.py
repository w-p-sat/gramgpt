import argparse
import asyncio
import errno
import json
import msvcrt
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from uuid import UUID, uuid4

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / "data" / "runtime"
HOST = "127.0.0.1"
HEALTH = {8000: "/api/health", 5173: "/"}


@contextmanager
def run_lock(runtime):
    runtime.mkdir(parents=True, exist_ok=True)
    with (runtime / "run.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            if exc.errno != errno.EACCES:
                raise
            yield False
        else:
            try:
                yield True
            finally:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


def check_ports(ports):
    for port in ports:
        with socket.socket() as probe:
            try:
                probe.bind((HOST, port))
            except OSError as exc:
                raise RuntimeError(f"Порт {port} зайнятий або недоступний") from exc


def healthy(port, path):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://{HOST}:{port}{path}", timeout=1) as response:
            return 200 <= response.status < 300 and (
                path != "/api/health" or json.load(response).get("status") == "healthy"
            )
    except (OSError, ValueError, urllib.error.URLError):
        return False


def supervise(runtime, services, readiness, startup_timeout=30, shutdown_timeout=25):
    state = runtime / "active"
    with run_lock(runtime) as acquired:
        if not acquired:
            raise RuntimeError("GramGPT уже запущено")
        check_ports(readiness)
        marker = runtime / f"stop-{uuid4().hex}"
        pending = runtime / "active.pending"
        pending.write_text(marker.name, encoding="ascii")
        pending.replace(state)
        children = []
        try:
            for command, cwd in services:
                if marker.exists():
                    break
                children.append(subprocess.Popen([*command, str(marker)], cwd=cwd))
            deadline = time.monotonic() + startup_timeout
            ready = False
            while not marker.exists():
                if any(child.poll() is not None for child in children):
                    raise RuntimeError("Один із процесів завершився. Перевірте журнал у консолі")
                if not ready and all(healthy(port, path) for port, path in readiness.items()):
                    ready = True
                    print(f"GramGPT доступний на http://{HOST}:5173", flush=True)
                if not ready and time.monotonic() >= deadline:
                    raise RuntimeError("Не пройдено перевірку готовності")
                time.sleep(0.25)
        except KeyboardInterrupt:
            pass
        finally:
            marker.touch()
            deadline = time.monotonic() + shutdown_timeout
            for child in children:
                try:
                    child.wait(timeout=max(0, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    print("Час завершення вичерпано. Зупиняю дочірній процес", file=sys.stderr)
                    child.kill()
                    child.wait()
            state.unlink(missing_ok=True)
            marker.unlink(missing_ok=True)


def request_stop(runtime, timeout=30):
    with run_lock(runtime) as acquired:
        if acquired:
            print("GramGPT вже зупинено")
            return
        try:
            name = (runtime / "active").read_text(encoding="ascii")
        except FileNotFoundError:
            time.sleep(0.25)
            name = (runtime / "active").read_text(encoding="ascii")
        token = name.removeprefix("stop-")
        if name == token or len(token) != 32 or UUID(hex=token).hex != token:
            raise RuntimeError("Некоректний ідентифікатор локального запуску")
        (runtime / name).touch()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with run_lock(runtime) as acquired:
            if acquired:
                print("GramGPT зупинено")
                return
        time.sleep(0.25)
    raise RuntimeError("Не вдалося підтвердити зупинку вчасно")


async def run_backend(marker):
    import uvicorn

    server = uvicorn.Server(uvicorn.Config(
        "main:app", host=HOST, port=8000, timeout_graceful_shutdown=15,
    ))

    async def listen_for_stop():
        while not marker.exists():
            await asyncio.sleep(0.25)
        server.should_exit = True

    listener = asyncio.create_task(listen_for_stop())
    try:
        await server.serve()
    finally:
        listener.cancel()
        await asyncio.gather(listener, return_exceptions=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("start", "stop", "backend"))
    parser.add_argument("marker", type=Path, nargs="?")
    args = parser.parse_args()
    if args.action == "backend":
        sys.path.insert(0, str(ROOT / "backend"))
        asyncio.run(run_backend(args.marker))
        return
    try:
        if args.action == "stop":
            request_stop(RUNTIME)
        else:
            node = shutil.which("node")
            if not node or not (ROOT / "frontend/node_modules/vite").is_dir():
                raise RuntimeError("Потрібні Node.js і встановлені залежності frontend")
            supervise(RUNTIME, [
                ([sys.executable, str(Path(__file__).resolve()), "backend"], ROOT / "backend"),
                ([node, "local_vite.mjs"], ROOT / "frontend"),
            ], HEALTH)
    except (OSError, RuntimeError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
