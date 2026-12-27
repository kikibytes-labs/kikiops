"""Mac controls for an enrolled autopilot. Never start a cycle on a page read."""
import json
import os
from pathlib import Path
import subprocess
import threading
import time

from . import autopilot
from .config import read_private
from .dashboard import project_view
from .merge_broker import host_settings, LimaBridge, outside_source

ROOT = Path(__file__).parent


class AutopilotView:
    def __init__(self, path):
        self.path = outside_source(path)
        self.configuration = self.settings()
        settings = self.configuration[1]
        # Use the same fixed project, VM and paths as the host integration bridge.
        LimaBridge(settings)
        self.helper = [settings["limactl"], "shell", "--workdir", settings["source"],
                       "--preserve-env=false", "--reconnect=false", settings["vm"], "--",
                       "/usr/bin/python3", "-B", "-c", (ROOT/"dashboard_snapshot.py").read_text(),
                       settings["config"], settings["project"]]
        self.controller = settings["enrollment"]["controller_id"]
        self.last = None
        self.until = 0
        self.worker = None
        self.error = None
        self.stop = threading.Event()
        self.reading = threading.Lock()
        self.commands = threading.RLock()

    def settings(self):
        raw = json.loads(read_private(self.path, 32_000))
        settings, _ = host_settings(Path(raw["broker_config"]))
        if settings.get("ready_events") != "push_pull_request_only":
            raise ValueError("Expected the reviewed autopilot configuration")
        return raw, settings

    def call(self, action, **fields):
        if self.settings() != self.configuration:
            raise ValueError("Restart the dashboard after changing enrollments")
        data = json.dumps(dict(action=action, controller=self.controller, **fields), ensure_ascii=False).encode()
        if len(data) > 8192:
            raise ValueError("Request exceeds limit")
        env = {k: os.environ[k] for k in ("HOME","USER","LOGNAME","PATH","TMPDIR","LANG","LC_ALL") if k in os.environ}
        try:
            result = subprocess.run(self.helper, input=data, capture_output=True, timeout=30, env=env)
        finally:
            # After a command, or a read that failed, no earlier answer may be reused.
            self.until = 0
        if result.returncode or len(result.stdout)>4_000_001:
            raise ValueError("KikiOps VM unavailable or busy")
        return json.loads(result.stdout)

    def status(self, status="all", page=0, task_id=0, review_id=0):
        # One read of the VM at a time. Those that waited use its answer.
        if not self.reading.acquire(timeout=20):
            raise ValueError("KikiOps VM busy")
        try:
            if not self.last or time.monotonic() >= self.until or self.last[0] != task_id:
                self.last = (task_id, self.call("status", selected=task_id))
                self.until = time.monotonic()+4
            snapshot = self.last[1]
        finally:
            self.reading.release()
        view = project_view(snapshot, status, page, task_id, review_id, live=True)
        session = view["session"]
        if self.running():
            session["phase"] = "stopping" if self.stop.is_set() else "running"
        session["error"] = self.error
        return view

    def run(self):
        awake = None
        try:
            # Keeps the Mac awake for this cycle only, and never longer than this process.
            awake = subprocess.Popen(["/usr/bin/caffeinate", "-i", "-w", str(os.getpid())], stdin=subprocess.DEVNULL)
        except OSError:
            pass
        try:
            if self.configuration != self.settings() or self.stop.is_set():
                return
            result = autopilot.run(self.path, stopped=self.stop.is_set)
            if result["status"] == "attention":
                self.error = "attention"
        except Exception:
            self.error = "session_failed"
        finally:
            if awake:
                awake.terminate()
                awake.wait()

    def running(self):
        return bool(self.worker and self.worker.is_alive())

    def start(self):
        with self.commands:
            if self.running():
                return False
            self.error = None
            self.worker = threading.Thread(target=self.run, name="KikiOps autopilot")
            self.worker.start()
            return True

    def close(self):
        """The dashboard ends. A running cycle stops after its current step."""
        self.stop.set()
        return self.running()

    def command(self, action):
        if action == "stop":
            # Never waits for another request, and a Start that is still being confirmed sees it.
            self.stop.set()
            return self.call("stop", cycle=self.running()) is True
        with self.commands:
            if action not in ("start","recover") or self.running():
                return False
            self.stop.clear()
            answer = self.call(action)
            return self.start() if answer is True else answer

    def search(self, role, area, revision):
        """Only remembers what the next search looks for. It starts nothing."""
        return self.call("search", role=role, area=area, revision=revision) is True

    def decide(self, finding, action, revision, feedback):
        if action not in ("approve","deny","drop","continue","retry"):
            return False
        if action in ("continue","retry"):
            # As explicit as Start, and a cycle that already runs simply goes on. A Stop from here on wins.
            with self.commands:
                if not self.running():
                    self.stop.clear()
                if self.call(action, finding=finding, revision=revision, feedback=feedback) is not True:
                    return False
                self.start()
                return True
        outcome = self.call(action, finding=finding, revision=revision, feedback=feedback)
        if outcome == "withheld":
            return outcome
        if outcome is not True and outcome != "held":
            return False
        # A previous explicit Stop stays in effect until Start.
        if outcome is True and action != "drop" and not self.stop.is_set():
            self.start()
        return True
