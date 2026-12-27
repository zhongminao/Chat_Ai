"""Relay only authorized, bounded files into the current session's execution Pod."""
from ..storage.files import FileTooLarge, FileStore
from .artifacts import MAX_FILE_BYTES

MAX_FILES = 20
MAX_SESSION_BYTES = 20 * 1024 * 1024
MAX_REQUEST_BYTES = MAX_FILE_BYTES + 64 * 1024  # multipart headers/form overhead


def upload_content_length(headers):
    lengths = headers.getlist('content-length')
    if (len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdecimal()
            or 'transfer-encoding' in headers):
        raise ValueError('Content-Length required')
    if len(lengths[0]) > 7 or int(lengths[0]) > MAX_REQUEST_BYTES:
        raise FileTooLarge('File exceeds 4 MiB')
    return int(lengths[0])


def upload(store: FileStore, source, filename):
    """Caller holds registry.lock across authorization and the quota/write transaction."""
    store._check_root()
    present = tuple(store.root.glob('*.file.json'))
    if len(present) >= MAX_FILES:
        raise FileTooLarge('每个企业会话最多保存 20 个附件')
    size = sum(store.get(path.name.split('.', 1)[0])['size'] for path in present)
    return store.add(source, filename, max_bytes=min(MAX_SESSION_BYTES - size, MAX_FILE_BYTES))


def prepare_message(store, sandbox, text, identifiers):
    if not identifiers:
        return text, []
    if len(identifiers) != len(set(identifiers)) or len(identifiers) > MAX_FILES:
        raise ValueError('附件引用不能重复或超过 20 个')
    if sandbox is None:
        raise ValueError('企业沙箱未启用，不能发送文件')
    files = [store.get(identifier) for identifier in identifiers]
    if any(file.get('kind') == 'folder' or not 0 < file['size'] <= MAX_FILE_BYTES for file in files):
        raise ValueError('企业会话仅支持 4 MiB 以内的单个文件，不支持文件夹')
    if sum(file['size'] for file in files) > MAX_SESSION_BYTES:
        raise ValueError('附件总容量超过 20 MiB')
    rows = []
    for file in files:
        name = f"{file['id']}.{file['extension']}"
        with store.open_attachment(file) as stream:
            data = stream.read(MAX_FILE_BYTES + 1)
            if len(data) != file['size']:
                raise ValueError('附件已发生变化')
        target = sandbox.import_attachment(name, data)
        rows.append(f"附件：{file['name']}，路径：{target}")
    return '\n'.join(rows) + (f'\n\n{text}' if text else ''), files
