"""Run the notebook's original ROS executor locally using its line protocol."""
import json
import queue
import subprocess
import sys
import threading


class LocalNotebookTransport:
    def __init__(self, program, python=sys.executable):
        self.program = program
        self.python = python
        self.process = None
        self.responses = queue.Queue()
        self.reader = None
        self.lock = threading.Lock()

    @property
    def channel(self):
        return self

    def start(self):
        with self.lock:
            if self.process is not None:
                raise RuntimeError('El ejecutor del notebook ya fue iniciado')
            self.process = subprocess.Popen(
                [self.python, '-u', '-c', self.program],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            process = self.process
        self.reader = threading.Thread(target=self._read, args=(process,), daemon=True,
                                       name='NotebookRosReplies')
        self.reader.start()
        if self._receive(timeout=10).get('ready') is not True:
            raise RuntimeError('El ejecutor ROS del notebook no confirmó el arranque')

    def _read(self, process):
        try:
            for line in iter(process.stdout.readline, b''):
                if line.startswith(b'@RONY@'):
                    self.responses.put(json.loads(line[len(b'@RONY@'):].decode('utf-8')))
        except Exception as error:
            self.responses.put(error)
        finally:
            self.responses.put(RuntimeError('El ejecutor ROS del notebook cerró la conexión'))

    def sendall(self, data):
        with self.lock:
            if self.process is None or self.process.stdin.closed:
                raise RuntimeError('Sin conexión con el ejecutor ROS del notebook')
            self.process.stdin.write(data)
            self.process.stdin.flush()

    def _receive(self, timeout=60):
        try:
            response = self.responses.get(timeout=timeout)
        except queue.Empty:
            raise TimeoutError('El ejecutor ROS del notebook no respondió')
        if isinstance(response, Exception):
            raise response
        if not response.get('ok'):
            raise RuntimeError(response.get('error', 'El ejecutor ROS rechazó la solicitud'))
        return response

    def close(self):
        with self.lock:
            process = self.process
            if process is None:
                return
            # The original scheduler treats stdin EOF like a closed SSH channel.
            if not process.stdin.closed:
                process.stdin.close()
        try:
            process.wait(timeout=4)
        except subprocess.TimeoutExpired:
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        if self.reader is not None:
            self.reader.join(timeout=2)
        process.stdout.close()
