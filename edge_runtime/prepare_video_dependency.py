"""Bundle a hash-pinned, pure-Python 3.6 WebSocket client; never install into system Python."""
import hashlib
import json
from pathlib import Path
import sys
from urllib.parse import urlsplit
from urllib.request import urlopen

NAME = 'websocket_client-1.2.3-py3-none-any.whl'
SHA256 = '2eed4cc58e4d65613ed6114af2f380f7910ff416fc8c46947f6e76b6815f56c0'
DATACLASSES = 'dataclasses-0.8-py3-none-any.whl'


def prepare(directory, name=NAME, checksum=SHA256,
            metadata_url='https://pypi.org/pypi/websocket-client/1.2.3/json'):
    path = Path(directory) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == checksum:
        return
    with urlopen(metadata_url, timeout=20) as response:
        metadata = json.load(response)
    release = next(item for item in metadata['urls'] if item['filename'] == name)
    url = urlsplit(release['url'])
    if url.scheme != 'https' or url.hostname != 'files.pythonhosted.org':
        raise ValueError('Unexpected dependency source: ' + name)
    with urlopen(release['url'], timeout=30) as response:
        wheel = response.read(100001)
    if hashlib.sha256(wheel).hexdigest() != checksum:
        raise ValueError('Dependency checksum mismatch: ' + name)
    path.write_bytes(wheel)


def prepare_edge_dependencies(directory):
    prepare(directory)
    prepare(directory, DATACLASSES,
            '0201d89fa866f68c8ebd9d08ee6ff50c0b255f8ec63a71c16fda7af82bb887bf',
            'https://pypi.org/pypi/dataclasses/0.8/json')


if __name__ == '__main__':
    if '--with-caw' in sys.argv[2:]:
        prepare_edge_dependencies(sys.argv[1])
    else:
        prepare(sys.argv[1])
    print('Isolated Python 3.6 dependencies verified.')
