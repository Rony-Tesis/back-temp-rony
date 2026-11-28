"""Build a portable edge archive. Existing JetMax installations can supply their own environment."""
import argparse
import json
from pathlib import Path
import re
import shutil
import tarfile
import tempfile
from urllib.parse import urlsplit

from prepare_video_dependency import DATACLASSES, NAME, prepare_edge_dependencies

EDGE = Path(__file__).resolve().parent
BACKEND = EDGE.parent
YOLO = BACKEND.parent / 'rony-yolo-isaac'

EDGE_FILES = (
    'run_edge.py', 'video.py', 'controller.py', 'plans.py', 'outbox.py',
    'yolo_tensorrt.py', 'network_check.py', 'activate.sh', 'start.sh', 'install.sh',
    'rony-edge.service',
    'notebook_commands.py', 'notebook_transport.py', 'notebook_edge.py',
)
CAW_FILES = (
    'runtime/continuous_notebook.py',
    'MovimientoRony/Rony_YOLO11n_CAW_PSO_Ciclo_Continuo.ipynb',
    'scripts/rony_ciclo_caw.py', 'scripts/perfil_tiempo_caw_pso.json', 'scripts/microprueba_ros_original.py',
    'scripts/conexion_jetmax/bridge.py', 'scripts/conexion_jetmax/cinematica_nativa.py',
    'scripts/conexion_jetmax/compilador_consignas.py', 'scripts/conexion_jetmax/programa_jetson_ros.py',
    'scripts/conexion_jetmax/sombra_sdk.py', 'scripts/conexion_jetmax/validaciones_nativas.py',
    'scripts/conexion_jetmax/vista_previa_offline.py',
    'rony_motion/__init__.py', 'rony_motion/planning.py', 'rony_motion/vendor/__init__.py',
    'rony_motion/vendor/core.py', 'rony_motion/vendor/provenance.json',
    'SImulacion/Simulacion-Rony/scripts/optimizacion/__init__.py',
    'SImulacion/Simulacion-Rony/scripts/optimizacion/rony_caw_pso.py',
    'SImulacion/Simulacion-Rony/scripts/optimizacion/rony_pso.py',
    'SImulacion/Simulacion-Rony/scripts/optimizacion/rony_trayectorias_fase3.py',
)


def write_environment(config_path, destination):
    config = json.loads(config_path.read_text(encoding='utf-8-sig'))
    api, token = config.get('cloud_api_url', ''), config.get('device_token', '')
    url = urlsplit(api)
    if (url.scheme != 'https' or not url.hostname or url.hostname.endswith('.invalid')
            or url.username or url.password or url.query or url.fragment
            or url.path not in ('', '/') or any(c.isspace() for c in api)):
        raise ValueError('Configura la URL HTTPS del agente antes de empaquetar una instalación nueva.')
    if not re.fullmatch('[a-fA-F0-9]{64}', token):
        raise ValueError('Falta la clave privada del dispositivo en la configuración local.')
    destination.write_bytes(('RONY_API_URL=' + api + '\nRONY_DEVICE_ID=jetmax-01\nRONY_DEVICE_TOKEN='
                             + token + '\n').encode('utf-8'))
    destination.chmod(0o600)


def package(archive_path, config_path=None):
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    vendor = archive_path.parent / 'vendor'
    prepare_edge_dependencies(vendor)
    with tempfile.TemporaryDirectory(dir=str(archive_path.parent)) as temporary:
        work = Path(temporary)
        bundle = work / 'bundle'
        bundle.mkdir()
        for name in EDGE_FILES:
            content = (EDGE / name).read_bytes()
            (bundle / name).write_bytes(content.replace(b'\r\n', b'\n'))
        for name in ('robot_agent/agent.py', 'adapters/mira_vision.py',
                     'adapters/runtime_profile.py', 'adapters/worker_support.py'):
            path = bundle / name
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(BACKEND / name, path)
        for name in CAW_FILES:
            path = bundle / 'caw' / name
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(YOLO / name, path)
        shutil.copyfile(YOLO / 'runtime/rony_profile.json', bundle / 'rony_profile.json')
        (bundle / 'vendor').mkdir()
        for name in (NAME, DATACLASSES):
            shutil.copyfile(vendor / name, bundle / 'vendor' / name)
        if config_path:
            write_environment(config_path, bundle / 'edge.env')
        temporary_archive = work / 'edge.tar.gz'
        with temporary_archive.open('xb') as output:
            temporary_archive.chmod(0o600)
            with tarfile.open(fileobj=output, mode='w:gz') as archive:
                archive.add(bundle, arcname='.')
        temporary_archive.replace(archive_path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, help='Optional private configuration for a fresh install.')
    parser.add_argument('--output', type=Path, default=EDGE / 'dist' / 'rony-edge.tar.gz')
    args = parser.parse_args()
    package(args.output.resolve(), args.config)
    print(args.output.resolve())


if __name__ == '__main__':
    main()
