"""Exercise the exact notebook through the cloud command boundary without hardware."""
import ast
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

import numpy as np

from agent import Profile
from notebook_edge import (IdleNotebookVision, NotebookEndpoint, NotebookModel, POLICY, PROJECT,
                           cycle_context, load_notebook_modules)
from outbox import Outbox

PROFILE = PROJECT / 'runtime' / 'rony_profile.json'


class NotebookEdgeTest(unittest.TestCase):
    def test_idle_notebook_inference_reports_detection_without_motion_target(self):
        load_notebook_modules()
        from runtime.continuous_notebook import load_vision

        class Detector:
            names = {0: 'aluminum', 1: 'cardboard', 2: 'plastic'}
            closed = False

            def predict(self, image, **options):
                box = SimpleNamespace(cls=[2], conf=[.95], xyxy=[np.array([280, 200, 350, 275])])
                return [SimpleNamespace(boxes=[box], names=self.names)]

            def close(self):
                self.closed = True

        image = np.zeros((480, 640, 3), dtype=np.uint8)
        camera = SimpleNamespace(snapshot=lambda: (1, time.monotonic(), image))
        detector = Detector()
        cv2 = SimpleNamespace(Rodrigues=lambda _: (np.eye(3), None))
        idle = IdleNotebookVision(camera, lambda: detector, lambda model: load_vision(
            dict(cv2=cv2, np=np, model=model, DEVICE=0)))
        capture = SimpleNamespace(condition=threading.Lock(), jpeg=b'jpg', sequence=1,
                                  captured_at=time.monotonic(), fps=20.)
        driver = SimpleNamespace(current_pose=lambda: dict(x=0., y=-162.94, z=212.8, gripperAngle=0.))
        with tempfile.TemporaryDirectory() as tmp:
            outbox = Outbox(Path(tmp) / 'test.sqlite')
            endpoint = NotebookEndpoint(None, outbox, lambda: True, Profile(PROFILE), driver,
                                        capture, None, idle)
            idle.start()
            try:
                deadline = time.monotonic() + 2
                while not idle.detections() and time.monotonic() < deadline:
                    time.sleep(.01)
                packet = endpoint.packet('jetmax-01', 1)
                self.assertEqual('plastic', packet['detection']['category'])
                self.assertIsNone(packet['targetDetection'])
                self.assertEqual(0, packet['stableFrames'])
                self.assertEqual('idle', packet['robotState']['state'])
                self.assertEqual([], outbox.pending())
            finally:
                idle.close()
                outbox.close()
            self.assertTrue(detector.closed)

    def test_api_invokes_the_original_continuous_cycle_and_records_result(self):
        caw = load_notebook_modules()

        class Camera:
            error = None

            def __init__(self):
                self.frame = np.zeros((480, 640, 3), dtype=np.uint8)
                self.sequence = 0

            def snapshot(self):
                return self.sequence, time.monotonic(), self.frame

            def next_frame(self, after, cancelled):
                if cancelled.is_set():
                    raise self.cancel_exception()
                self.sequence = after + 1
                return self.snapshot()

        class Detector:
            names = {0: 'aluminum', 1: 'cardboard', 2: 'plastic'}

            def predict(self, image, **options):
                box = SimpleNamespace(cls=[2], conf=[.95], xyxy=[np.array([280, 200, 350, 275])])
                return [SimpleNamespace(boxes=[box], names=self.names)]

        class Bridge:
            def start(self):
                pass

            def close(self):
                pass

            def status(self):
                return dict(zip(('x', 'y', 'z'), cfg['home']))

            def gripper(self, angle, duration):
                self.angle = angle

        camera = Camera()
        capture = SimpleNamespace(condition=threading.Lock(), jpeg=b'jpg', sequence=1,
                                  captured_at=time.monotonic(), fps=20.)
        driver = SimpleNamespace(current_pose=lambda: dict(x=0., y=-162.94, z=212.8, gripperAngle=0.))
        authorization = {flag: True for flag in caw.CYCLE_SESSION_FLAGS}
        authorization['authorization'] = caw.CYCLE_SESSION_TOKEN
        mock_cv = SimpleNamespace(Rodrigues=lambda _: (np.eye(3), None))
        with tempfile.TemporaryDirectory() as tmp, patch.dict('sys.modules', cv2=mock_cv):
            root = Path(tmp)
            bundle = cycle_context(PROJECT, authorization, 'fake', root,
                                   NotebookModel(Detector()), camera, None)
            cfg = bundle['config_ciclo']
            self.assertEqual('continuous', cfg['caw_pipeline'])
            self.assertEqual([35., 60., 85.], [cfg['caw_destinations'][key]['rotation_deg']
                                              for key in ('aluminum', 'cardboard', 'plastic')])
            finished = threading.Event()

            class Runner(bundle['CycleRunner']):
                def wait_motion(self, duration):
                    self.check()

                def wait_status(self, *arguments):
                    self.check()

                def update(self, **values):
                    before = self.snapshot()
                    super().update(**values)
                    endpoint.notice(before, self.snapshot())
                    if values.get('count') == 1:
                        finished.set()
                        self.cancelled.wait(2)

            def make():
                return Runner(cfg, camera, bundle['detectar_residuos'], bundle['pixel_to_target'],
                              bridge_factory=lambda _: Bridge(), sleep=lambda _: None)

            outbox = Outbox(root / 'test.sqlite')
            endpoint = NotebookEndpoint(make, outbox, lambda: True, Profile(PROFILE), driver, capture, None)
            plan = dict(purpose='continuous_cycle', sha256='fake', duration_ms=1000,
                        reference=dict(cycle_phase='continuous', category='plastic'))

            def planned(_, folder, *args):
                folder.mkdir(parents=True)
                return plan, []

            def command(action):
                return dict(id=str(uuid.uuid4()), action=action, bootId=endpoint.boot_id, validForSeconds=5)

            try:
                with patch.object(caw, 'plan_continuous_cycle', side_effect=planned) as planner, \
                     patch.object(caw, 'execute_transfer') as execute, \
                     patch.object(caw, 'require_execution_authorization'):
                    endpoint.enqueue(command('arm'))
                    endpoint.tick()
                    self.assertTrue(finished.wait(3), endpoint.snapshot())
                    planner.assert_called_once()
                    execute.assert_called_once()
                    self.assertEqual(85., planner.call_args[0][7]['rotation_deg'])
                    packet = endpoint.packet('jetmax-01', 1)
                    self.assertEqual(POLICY, packet['motionPolicy'])
                    self.assertEqual('unverified', packet['operations'][0]['result'])
                    self.assertTrue(packet['cameraOnline'])
                    self.assertEqual(20., packet['framesPerSecond'])
                    capture.captured_at = time.monotonic() - 6
                    stale_packet = endpoint.packet('jetmax-01', 2)
                    self.assertFalse(stale_packet['cameraOnline'])
                    self.assertEqual(0., stale_packet['framesPerSecond'])
                    endpoint.enqueue(command('cancel'))
                    endpoint.tick()
                    endpoint.worker.join(2)
                    self.assertFalse(endpoint.active)
                    self.assertTrue(endpoint.runner.cancelled.is_set())
            finally:
                endpoint.close()
                outbox.close()

    def test_notebook_adapters_use_python36_grammar(self):
        for name in ('notebook_edge.py', 'notebook_commands.py', 'notebook_transport.py'):
            ast.parse(Path(__file__).with_name(name).read_text(), feature_version=(3, 6))
