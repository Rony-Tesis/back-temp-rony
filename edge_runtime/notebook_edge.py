"""Transport adapters around the original notebook's complete CAW-PSO cycle."""
from collections import namedtuple
import copy
from datetime import datetime, timezone
from functools import partial
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace
import uuid

from notebook_commands import NotebookCommands
from notebook_transport import LocalNotebookTransport

POLICY = 'notebook-continuous-caw-pso-v1'
LABELS = {'aluminum': 'Aluminio', 'cardboard': 'Cartón', 'plastic': 'Plástico'}
Frame = namedtuple('Frame', 'jpeg')
LOG = logging.getLogger('rony.notebook')
ROOT = Path(__file__).resolve().parent
PROJECT = ROOT / 'caw' if (ROOT / 'caw').is_dir() else ROOT.parent.parent / 'rony-yolo-isaac'


def load_notebook_modules():
    paths = [str(PROJECT), str(PROJECT / 'scripts')]
    if sys.version_info < (3, 7):
        paths.append(str(ROOT / 'vendor' / 'dataclasses-0.8-py3-none-any.whl'))
    for path in paths:
        if path not in sys.path:
            sys.path.insert(0, path)
    import rony_ciclo_caw
    return rony_ciclo_caw


def verify_native(driver):
    from sombra_sdk import NATIVE_SHA256, read_sources
    if hashlib.sha256(Path(driver.kinematics.__file__).read_bytes()).hexdigest() != NATIVE_SHA256:
        raise RuntimeError('La cinemática instalada difiere de la usada por el notebook')
    read_sources(Path('/usr/local/lib/python3.6/dist-packages/hiwonder-1.0-py3.6.egg'))


class NotebookCamera:
    def __init__(self, capture, decode):
        self.capture = capture
        self.decode = decode
        self.lock = threading.Lock()
        self.frame_sequence, self.frame = 0, None

    def decoded(self, sequence, jpeg):
        with self.lock:
            if sequence > self.frame_sequence:
                self.frame, self.frame_sequence = self.decode(jpeg), sequence
            return self.frame

    @property
    def error(self):
        return self.capture.error

    def snapshot(self):
        with self.capture.condition:
            seq, at, jpeg = self.capture.sequence, self.capture.captured_at, self.capture.jpeg
        return seq, at, self.decoded(seq, jpeg) if jpeg is not None else None

    def next_frame(self, after, cancelled):
        while not cancelled.is_set():
            try:
                seq, data, at = self.capture.latest(after, timeout=.2)
            except TimeoutError:
                if self.error is not None:
                    raise self.error
                continue
            return seq, at, self.decoded(seq, data)
        raise self.cancel_exception()


def cycle_context(project, session, camera_url, state_dir, model, camera, programs):
    import cv2
    caw = load_notebook_modules()
    from runtime.continuous_notebook import load_cycle

    # A missing or incomplete authorization prevents arming, before model/ROS motion.
    caw.session_transfer_authorizer(session)
    context = dict(vars(caw), copy=copy, math=math, time=time, cv2=cv2, model=model,
                   DEVICE=0, RAIZ=project, ROOT_F54=project,
                   CAMERA_URL=camera_url, RONY_HOST='localhost', RONY_USER='', RONY_PASSWORD='',
                   CARPETA_CAPTURAS=state_dir / 'captures', START_FULL_CYCLE=True,
                   LOADED_TRANSFER_VALIDATED=True, _SESION_CICLO=session)
    loaded = load_cycle(context)
    loaded['config_ciclo']['caw_results'] = str(state_dir / 'notebook-cycles')
    camera.cancel_exception = loaded['CycleCancelled']
    loaded['local_bridge'] = partial(caw.cycle_bridge, transport_factory=lambda _: programs())
    return loaded


class NotebookModel:
    """Expose the installed TensorRT engine through the notebook's prediction interface."""

    def __init__(self, detector):
        self.detector = detector
        self.names = detector.names

    def predict(self, source, **options):
        import numpy as np
        if options.get('imgsz') != 640 or options.get('agnostic_nms') is not True:
            raise ValueError('El motor instalado no admite las opciones de inferencia del notebook')
        result = self.detector.predict(source, **options)[0]
        boxes = [SimpleNamespace(cls=np.asarray(box.cls), conf=np.asarray(box.conf), xyxy=box.xyxy)
                 for box in result.boxes]
        return [SimpleNamespace(boxes=boxes, names=result.names)]


class IdleNotebookVision:
    """Read-only notebook detections. Releases TensorRT before the cycle starts."""

    def __init__(self, camera, model_factory, context_factory):
        self.camera = camera
        self.model_factory = model_factory
        self.context_factory = context_factory
        self.stop = threading.Event()
        self.worker = None
        self.last = (0., [])

    def start(self):
        if self.worker is not None and self.worker.is_alive():
            return
        self.stop.clear()
        self.worker = threading.Thread(target=self.run, name='NotebookPreviewInference', daemon=True)
        self.worker.start()

    def close(self):
        self.stop.set()
        if self.worker is not None:
            self.worker.join(timeout=5)
            if self.worker.is_alive():
                raise RuntimeError('El análisis en espera todavía está liberando TensorRT')
        self.last = (0., [])

    def detections(self):
        at, items = self.last
        return items if time.monotonic() - at < 1. else []

    def run(self):
        while not self.stop.is_set():
            try:
                detector = self.model_factory()
                try:
                    context = self.context_factory(NotebookModel(detector))
                    after = 0
                    while not self.stop.is_set():
                        seq, at, frame = self.camera.snapshot()
                        if seq > after and frame is not None and time.monotonic() - at < 1.:
                            after = seq
                            boxes, _ = context['detectar_residuos'](frame)
                            items = [dict(box, **context['pixel_to_target'](box['cx'], box['cy']))
                                     for box in boxes]
                            self.last = (at, items)
                        self.stop.wait(context['DETECTION_PERIOD'])
                finally:
                    detector.close()
            except Exception:
                self.last = (0., [])
                LOG.exception('Falló el análisis de cámara del notebook en espera')
                self.stop.wait(2)


class NotebookEndpoint(NotebookCommands):
    def __init__(self, create_runner, outbox, healthy, profile, driver, capture, manual,
                 idle_vision=None):
        super().__init__(create_runner, outbox, healthy, manual)
        self.profile, self.driver, self.capture = profile, driver, capture
        self.vision = self
        self.cycle_count = outbox.completed_cycles()
        self.operation = None
        self.operation_started = 0.
        self.idle_vision = idle_vision

    def visible_detections(self, snapshot):
        if snapshot['active']:
            return snapshot.get('detections') or []
        return self.idle_vision.detections() if self.idle_vision and not self.manual_active else []

    @staticmethod
    def detection(item):
        if not item or item.get('class_name') not in LABELS:
            return None
        category = item['class_name']
        return dict(residue=LABELS[category], shortName=LABELS[category], category=category,
                    confidence=item['confidence'], pixel={'x': item['cx'], 'y': item['cy']},
                    offsetMm={'x': item['offset_x'], 'y': item['offset_y']},
                    targetMm={'x': item['target_x'], 'y': item['target_y']},
                    destination=LABELS[category] + ' · destino provisional del notebook')

    def latest(self):
        with self.capture.condition:
            frame = Frame(self.capture.jpeg) if self.capture.jpeg is not None else None
            return self.capture.sequence, frame, self.capture.captured_at, None

    def preview(self, after):
        seq, jpeg, at = self.capture.latest(after, timeout=.25)
        detections = self.visible_detections(self.snapshot())
        boxes = [(int(d['x1']), int(d['y1']), int(d['x2']), int(d['y2']),
                  d['class_name'], d['confidence']) for d in detections]
        return seq, jpeg, at, boxes

    def notice(self, before, after):
        target = self.detection(after.get('target'))
        if before.get('target') is None and target is not None:
            self.operation, self.operation_started = target, time.monotonic()
        completed = after.get('count', 0) > before.get('count', 0)
        if self.operation is None or not (completed or after.get('done')):
            return
        target, self.operation = self.operation, None
        self.outbox.operation(dict(id=str(uuid.uuid4()), completedAt=datetime.now(timezone.utc).isoformat(),
                                 residue=target['residue'], category=target['category'],
                                 confidence=target['confidence'], result='unverified' if completed else 'failure',
                                 durationMs=max(0, int((time.monotonic() - self.operation_started) * 1000)),
                                 destination=target['destination'], depositConfirmed=None))
        if completed:
            self.cycle_count += 1

    def packet(self, device_id, sequence):
        snapshot = self.snapshot()
        active = snapshot['active']
        error = snapshot.get('error')
        target = self.detection(snapshot.get('target')) if active else None
        detections = [self.detection(item) for item in self.visible_detections(snapshot)]
        _, frame, at, _ = self.latest()
        camera_online = frame is not None and time.monotonic() - at < 5
        try:
            pose = self.driver.current_pose()
        except RuntimeError:
            pose = None
        label = snapshot.get('phase') or 'Listo · ciclo continuo del notebook'
        state = ('manual' if self.manual_active else 'fault' if error else 'moving' if target and active else
                 'waiting' if active else 'cancelled' if self.runner and self.runner.cancelled.is_set() else
                 self.manual_state or 'idle')
        stage = min(5, max(0, int(snapshot.get('stage_index', 0)))) if target else int(active)
        pwm = pose['gripperAngle'] if pose else None
        return dict(deviceId=device_id, bootId=self.boot_id, sequence=sequence,
                    profileSha256=self.profile.sha256, motionPolicy=POLICY,
                    robotState=dict(connected=pose is not None, state=state, stepLabel=label[:200],
                                    autoEnabled=active, cycleActive=active or self.manual_active, holdingObject=None,
                                    completedGrasps=self.cycle_count, completedCycles=self.cycle_count,
                                    reportedPosition={key: pose[key] for key in ('x', 'y', 'z')} if pose else None,
                                    gripperAngle=pwm, reportedJoints=pose.get('joints') if pose else None,
                                    telemetryAt=None, error=error[:200] if error else None,
                                    provisionalDestinations=True),
                    cameraOnline=camera_online, framesPerSecond=self.capture.fps if camera_online else 0.,
                    detection=next((item for item in detections if item), target) if camera_online else None,
                    targetDetection=target if camera_online else None,
                    stableFrames=self.profile.values['STABLE_FRAMES'] if target else 0,
                    requiredStableFrames=self.profile.values['STABLE_FRAMES'],
                    process=dict(stageIndex=stage, elapsedMs=0, stageElapsedMs=0, stageDurationsMs=[0] * 6,
                                 progressPercent=stage * 100 / 6., completed=False, lastResult=None,
                                 gripperClosed=pwm is not None and pwm >= 75),
                    jpeg=None, operations=self.outbox.pending(), acknowledgedCommands=[])


def run(args, profile, driver, camera_url, capture, stop):
    import cv2
    import numpy as np
    from agent import Executor
    from outbox import Outbox
    import plans
    from run_edge import CloudClient
    from video import VideoClient
    from yolo_tensorrt import TensorRtYolo

    caw = load_notebook_modules()
    from runtime.continuous_notebook import load_vision
    state_dir = Path(args.state_dir)
    session_file = state_dir / 'caw-session.json'
    outbox = Outbox(state_dir / 'operations.sqlite3')
    references = []

    def decode(jpeg):
        frame = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
        if frame is None:
            raise ValueError('JPEG inválido')
        return frame

    camera = NotebookCamera(capture, decode)
    idle_vision = IdleNotebookVision(
        camera, lambda: TensorRtYolo(args.model_dir),
        lambda model: load_vision(dict(cv2=cv2, np=np, model=model, DEVICE=0)))
    def healthy():
        return not stop.is_set() and references and references[0].healthy()

    def create_runner():
        session = json.loads(session_file.read_text(encoding='utf-8-sig'))
        caw.session_transfer_authorizer(session)
        verify_native(driver)
        if not healthy():
            raise RuntimeError('La API todavía no está conectada')
        program = caw.build_remote_program()
        if session.get('operator_runs_notebook') is not True:
            raise RuntimeError('La autorización no corresponde al ciclo físico del notebook')

        idle_vision.close()
        if not healthy():
            raise RuntimeError('Se perdió la conexión a la API mientras se preparaba YOLO')
        # TensorRT contexts are thread-affine. Build the engine on the notebook worker.
        context = cycle_context(caw.ROOT, session, camera_url, state_dir, None, camera,
                                lambda: LocalNotebookTransport(program))

        class ObservedRunner(context['CycleRunner']):
            def run(self):
                detector = TensorRtYolo(args.model_dir)
                try:
                    context['model'] = NotebookModel(detector)
                    super().run()
                finally:
                    detector.close()

            def update(self, **values):
                before = self.snapshot()
                super().update(**values)
                endpoint.notice(before, self.snapshot())

        return ObservedRunner(context['config_ciclo'], camera, context['detectar_residuos'],
                              context['pixel_to_target'], bridge_factory=context['local_bridge'])

    # Manual controls are independent of the automatic notebook. ROS publishers
    # exist only for the lifetime of a manual operation.
    def manual(action, cancelled):
        executor = Executor(driver, profile)
        try:
            driver.open_publishers()
            if cancelled.is_set() or not healthy():
                raise RuntimeError('Control manual cancelado antes de iniciar')
            pose = driver.current_pose()
            identity = str(uuid.uuid4())
            request = dict(id=identity, expected={k: pose[k] for k in ('x', 'y', 'z', 'gripperAngle')},
                           profileSha256=profile.sha256, calibrationSha256=driver.calibration()['sha256'])
            if action == 'reset':
                executor.submit(dict(request, steps=plans.reset(profile, pose)))
            else:
                executor.submit_manual(dict(request, action=action))
            while True:
                job = executor.state()['job']
                if job['state'] != 'running':
                    if job['state'] != 'completed':
                        raise RuntimeError(job['error'] or 'Control manual detenido')
                    break
                executor.command(identity, 'heartbeat' if healthy() and not cancelled.is_set() else 'cancel')
                time.sleep(.1)
        finally:
            executor.close()
            driver.close_publishers()

    endpoint = NotebookEndpoint(create_runner, outbox, healthy, profile, driver, capture, manual,
                                idle_vision)
    api, token = os.environ['RONY_API_URL'], os.environ['RONY_DEVICE_TOKEN']
    client = CloudClient(api, token, os.environ.get('RONY_DEVICE_ID', 'jetmax-01'), endpoint)
    video = VideoClient(api, token, endpoint.boot_id, endpoint, client.healthy)
    client.video = video
    references.append(client)
    try:
        client.thread.start()
        video.thread.start()
        print('Planificación del ciclo: notebook CAW-PSO continuo', flush=True)
        while not stop.wait(.1):
            endpoint.tick()
            if not endpoint.active and not endpoint.manual_active:
                idle_vision.start()
    finally:
        try:
            endpoint.close()
        finally:
            try:
                idle_vision.close()
            finally:
                video.close()
                client.close()
                outbox.close()
