"""API command lifecycle for the original continuous notebook runner."""
import queue
import threading
import time
import uuid


class NotebookCommands:
    """The API owns when a session runs. The notebook owns every motion."""

    def __init__(self, create_runner, outbox, healthy, manual=None, clock=time.monotonic):
        self.create_runner = create_runner
        self.outbox = outbox
        self.healthy = healthy
        self.manual = manual
        self.clock = clock
        self.boot_id = str(uuid.uuid4())
        self.commands = queue.Queue()
        self.runner = None
        self.worker = None
        self.manual_worker = None
        self.manual_cancel = threading.Event()
        self.manual_state = None
        self.error = None
        self.closed = False

    @property
    def active(self):
        return self.worker is not None and self.worker.is_alive()

    @property
    def manual_active(self):
        return self.manual_worker is not None and self.manual_worker.is_alive()

    def enqueue(self, command):
        if (command['bootId'] != self.boot_id or str(uuid.UUID(command['id'])) != command['id']
                or command['action'] not in ('arm', 'cancel', 'reset', 'close-gripper', 'park')
                or not 0 < command['validForSeconds'] <= 10):
            raise ValueError('Comando remoto inválido o de otra sesión')
        if self.outbox.claim(command):
            self.commands.put((command['action'], self.clock() + command['validForSeconds']))

    def tick(self):
        if self.closed:
            return
        if self.active and not self.healthy():
            self.runner.cancelled.set()
        if self.manual_active and not self.healthy():
            self.manual_cancel.set()
        while True:
            try:
                action, expires_at = self.commands.get_nowait()
            except queue.Empty:
                return
            if self.clock() > expires_at:
                continue
            if action == 'cancel':
                if self.active:
                    self.runner.cancelled.set()
                if self.manual_active:
                    self.manual_cancel.set()
                continue
            if action != 'arm':
                if self.active or self.manual_active or not self.healthy():
                    continue
                if self.manual is None:
                    self.error = 'El control manual aún no está conectado'
                    continue
                self.error = None
                self.manual_cancel.clear()
                self.manual_worker = threading.Thread(target=self._run_manual, args=(action,), daemon=True)
                self.manual_worker.start()
                continue
            if self.active or self.manual_active or not self.healthy():
                continue
            try:
                self.runner = self.create_runner()
            except Exception as error:
                self.error = str(error)[:200]
                continue
            self.error = None
            self.manual_state = None
            self.worker = threading.Thread(target=self._run, daemon=True, name='NotebookCawCycle')
            self.worker.start()

    def _run(self):
        try:
            self.runner.run()
        except Exception as error:
            self.error = str(error)[:200]

    def _run_manual(self, action):
        try:
            self.manual(action, self.manual_cancel)
            self.runner = None
            self.manual_state = {'reset': 'idle', 'close-gripper': 'manual', 'park': 'parked'}[action]
        except Exception as error:
            self.error = str(error)[:200]

    def snapshot(self):
        state = self.runner.snapshot() if self.runner is not None else {}
        return dict(state, error=self.error or state.get('error'), active=self.active)

    def close(self):
        self.closed = True
        if self.manual_active:
            self.manual_cancel.set()
            self.manual_worker.join(timeout=12)
            if self.manual_active:
                raise RuntimeError('El control manual aún está cerrando su sesión')
        if self.active:
            self.runner.cancelled.set()
            self.worker.join(timeout=12)
            if self.active:
                raise RuntimeError('El ejecutor del notebook aún está cerrando su sesión')
