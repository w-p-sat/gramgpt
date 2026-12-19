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
# After start-up a crashed or hung service is restarted, at most this many times per window,
# so a persistent fault stops the stack instead of looping forever.
MAX_RESTARTS = 5
RESTART_WINDOW = 1800
HANG_TIMEOUT = 120
WATCH_INTERVAL = 5
# A backend event loop silent this long gets its thread stacks written to data/runtime before the
# supervisor's hang restart, so the blocking code can be identified (stacks only, no data).
STALL_DUMP_AFTER = 30


# Windows reports a client that dropped its connection before it was accepted with these codes.
# CPython's ProactorEventLoop treats any accept error as fatal and closes the listening socket, so
# one closed browser tab left port 8000 refusing every connection until the hang restart.
CLIENT_ABORTS = {64, 1236, 10053, 10054}


def keep_accepting(loop):
    proactor = getattr(loop, "_proactor", None)
    if proactor is None or getattr(proactor, "_keeps_accepting", False):
        return
    accept = proactor.accept

    def resilient(listener):
        outer = loop.create_future()
        current = [None]

        def start():
            current[0] = accept(listener)
            current[0].add_done_callback(settle)

        def settle(inner):
            if outer.done():
                return
            if inner.cancelled():
                outer.cancel()
                return
            error = inner.exception()
            if isinstance(error, OSError) and getattr(error, "winerror", None) in CLIENT_ABORTS \
                    and listener.fileno() != -1 and not loop.is_closed():
                start()
            elif error is not None:
                outer.set_exception(error)
            else:
                outer.set_result(inner.result())

        outer.add_done_callback(lambda done: current[0].cancel() if done.cancelled() else None)
        start()
        return outer

    proactor.accept = resilient
    proactor._keeps_accepting = True


def watch_event_loop(loop, target=RUNTIME, limit=STALL_DUMP_AFTER, interval=5):
    import faulthandler
    import threading

    beat = [time.monotonic()]

    def tick():
        beat[0] = time.monotonic()

    def watch():
        dumped = False
        while not loop.is_closed():
            try:
                loop.call_soon_threadsafe(tick)
            except RuntimeError:
                return
            time.sleep(interval)
            stalled = time.monotonic() - beat[0]
            if stalled > limit and not dumped:
                target.mkdir(parents=True, exist_ok=True)
                with open(target / f"backend-stall-{time.strftime('%Y%m%d-%H%M%S')}.log", "w", encoding="utf-8") as out:
                    out.write(f"Event loop silent for {stalled:.0f} s\n")
                    out.flush()
                    faulthandler.dump_traceback(out, all_threads=True)
                log(f"Цикл подій сервера не відповідає {stalled:.0f} с; стеки потоків записано в {target}")
            dumped = stalled > limit

    threading.Thread(target=watch, name="event-loop-watchdog", daemon=True).start()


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


def healthy(port, path, timeout=1):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://{HOST}:{port}{path}", timeout=timeout) as response:
            return 200 <= response.status < 300 and (
                path != "/api/health" or json.load(response).get("status") == "healthy"
            )
    except (OSError, ValueError, urllib.error.URLError):
        return False


def log(message):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), message, file=sys.stderr, flush=True)


def stop_child(child, timeout):
    try:
        child.wait(timeout=max(0, timeout))
    except subprocess.TimeoutExpired:
        log("Час завершення вичерпано. Зупиняю дочірній процес")
        child.kill()
        child.wait()


def supervise(runtime, services, readiness, startup_timeout=30, shutdown_timeout=25, hang_timeout=HANG_TIMEOUT,
              watch_interval=WATCH_INTERVAL, max_restarts=MAX_RESTARTS):
    state = runtime / "active"
    with run_lock(runtime) as acquired:
        if not acquired:
            if all(healthy(port, path, timeout=3) for port, path in readiness.items()):
                raise RuntimeError("GramGPT уже запущено і працює")
            raise RuntimeError("GramGPT уже запущено, але сервіс не відповідає. Наглядач перезапустить його "
                               "автоматично; якщо стан не зміниться за 3 хв, виконайте stop.ps1 і start.ps1")
        check_ports(readiness)
        marker = runtime / f"stop-{uuid4().hex}"
        pending = runtime / "active.pending"
        pending.write_text(marker.name, encoding="ascii")
        pending.replace(state)
        children = []
        checks = list(readiness.items())
        restarts = []
        silent = {}
        try:
            for command, cwd in services:
                if marker.exists():
                    break
                children.append(subprocess.Popen([*command, str(marker)], cwd=cwd))
            deadline = time.monotonic() + startup_timeout
            ready = False
            watched = 0.0
            while not marker.exists():
                instant = time.monotonic()
                for index, child in enumerate(children):
                    if child.poll() is None:
                        continue
                    if not ready:
                        raise RuntimeError("Один із процесів завершився. Перевірте журнал у консолі")
                    restarts = [at for at in restarts if instant - at < RESTART_WINDOW]
                    if len(restarts) >= max_restarts:
                        raise RuntimeError("Процес повторно аварійно завершується. Автоматичні перезапуски "
                                           "зупинено, перевірте журнал")
                    restarts.append(instant)
                    log(f"Процес {index + 1} завершився з кодом {child.returncode}. Перезапускаю")
                    command, cwd = services[index]
                    children[index] = subprocess.Popen([*command, str(marker)], cwd=cwd)
                    silent.pop(index, None)
                if not ready and all(healthy(port, path) for port, path in checks):
                    ready = True
                    print(f"GramGPT доступний на http://{HOST}:5173", flush=True)
                if not ready and instant >= deadline:
                    raise RuntimeError("Не пройдено перевірку готовності")
                if ready and instant - watched >= watch_interval:
                    watched = instant
                    for index, (port, path) in enumerate(checks[:len(children)]):
                        if healthy(port, path, timeout=3):
                            silent.pop(index, None)
                        elif instant - silent.setdefault(index, instant) > hang_timeout:
                            log(f"Сервіс на порту {port} не відповідає {hang_timeout} с. Перезапускаю")
                            children[index].kill()
                            children[index].wait()
                time.sleep(0.25)
        except KeyboardInterrupt:
            pass
        finally:
            marker.touch()
            deadline = time.monotonic() + shutdown_timeout
            for child in children:
                stop_child(child, deadline - time.monotonic())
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
        # Відкриті потоки статусів (SSE) завершуються одразу, щоб зупинка не чекала на них.
        stream = sys.modules.get("account_antispam")
        if stream is not None:
            stream.STATUS_BUS.close()
        server.should_exit = True

    listener = asyncio.create_task(listen_for_stop())
    keep_accepting(asyncio.get_running_loop())
    watch_event_loop(asyncio.get_running_loop())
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
