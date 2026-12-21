"""
Helpers for accessing personal user storage in an S3 bucket.

The personal storage bucket (``s3://lingvodoc`` by default) contains a subfolder for each
user, named exactly after the user's login (case-sensitive, no lowercasing).
"""

import base64
import datetime
import hashlib
import hmac
import io
import json
import logging
import mimetypes
import os
import tempfile
import zipfile
from urllib.parse import urlsplit

import minio

from minio.definitions import UploadPart
from minio.helpers import (
    get_md5_base64digest,
    get_sha256_hexdigest)
from minio.xml_marshal import marshal_complete_multipart


log = logging.getLogger(__name__)

DEFAULT_USER_STORAGE_BUCKET = 'lingvodoc'
UPLOAD_PART_SIZE = 5 * 1024 * 1024


def get_user_storage_config(settings):
    """
    Extracts S3 connection settings for personal user storage from ``[backend:storage.user]``.

    Expected keys: ``host`` (S3 endpoint URL or hostname), ``access_key``, ``secret_key``,
    ``bucket``, ``secure``. Optional key: ``region``.
    """

    storage = settings.get('storage') or {}
    user_storage = storage.get('user') or {}

    host = user_storage.get('host') or user_storage.get('endpoint_url')

    access_key = user_storage.get('access_key')
    if access_key is None:
        access_key = user_storage.get('aws_access_key_id')

    secret_key = user_storage.get('secret_key')
    if secret_key is None:
        secret_key = user_storage.get('aws_secret_access_key')

    bucket = user_storage.get('bucket') or DEFAULT_USER_STORAGE_BUCKET
    if bucket.startswith('s3://'):
        bucket = bucket[len('s3://'):].strip('/')

    secure = user_storage.get('secure', 'true')
    secure = str(secure).strip().lower() not in ('0', 'false', 'no', 'off')

    if not host:
        raise ValueError(
            'User storage S3 endpoint is not configured '
            '(expected [backend:storage.user] section with host key).')

    # minio.Minio expects endpoint hostname without scheme; scheme (if present) defines security.
    host = host.strip()
    if '://' in host:
        parts = urlsplit(host)
        if parts.scheme:
            secure = parts.scheme.lower() == 'https'
        host = parts.netloc or parts.path
    else:
        host = host.rstrip('/')

    if not host:
        raise ValueError('User storage S3 endpoint host is empty.')

    return {
        'host': host,
        'access_key': access_key,
        'secret_key': secret_key,
        'bucket': bucket,
        'secure': secure,
        'region': user_storage.get('region'),
    }


def get_user_storage_client(settings):
    """
    Creates MinIO client configured for S3 endpoint and returns it together with bucket name.
    """

    config = get_user_storage_config(settings)

    client = minio.Minio(
        config['host'],
        access_key=config['access_key'],
        secret_key=config['secret_key'],
        secure=config['secure'],
        region=config['region'])

    return client, config['bucket']


def user_storage_prefix(login):
    """
    Returns object prefix of user's personal folder in the bucket.

    Login is intentionally used as is, without lowercasing: folder names in the bucket are
    matched case-sensitively.
    """

    return f'{login}/'


def validate_user_storage_name(name):
    """
    Validates relative file path inside user's personal folder.
    """

    if not isinstance(name, str) or not name:
        raise ValueError('File name is required.')

    if '\x00' in name or '\\' in name or name.startswith('/') or name.endswith('/'):
        raise ValueError(f'Invalid file name: {name!r}')

    if any(part in ('', '.', '..') for part in name.split('/')):
        raise ValueError(f'Invalid file name: {name!r}')

    return name


def sanitize_user_storage_filename(filename):
    """
    Extracts safe file name for uploading into user's personal folder.
    """

    if not isinstance(filename, str) or not filename:
        raise ValueError('File name is required.')

    filename = os.path.basename(filename.replace('\\', '/')).strip()

    if not filename or filename in ('.', '..') or '\x00' in filename:
        raise ValueError(f'Invalid file name: {filename!r}')

    return filename


def user_storage_object_key(login, name):
    """
    Returns full object key in the bucket for file from user's personal folder.
    """

    return user_storage_prefix(login) + validate_user_storage_name(name)


def user_storage_exists(settings, login):
    """
    Checks whether the S3 bucket has a subfolder for the specified user login.
    """

    if not login:
        return False

    client, bucket = get_user_storage_client(settings)
    prefix = user_storage_prefix(login)

    for _ in client.list_objects(bucket, prefix=prefix, recursive=True):
        return True

    return False


def list_user_storage_logins(settings):
    """
    Returns sorted list of user logins that have personal storage folders in the bucket.
    """

    client, bucket = get_user_storage_client(settings)

    logins = set()

    for obj in client.list_objects(bucket, recursive=False):
        name = getattr(obj, 'object_name', None) or ''
        if not name:
            continue

        if getattr(obj, 'is_dir', False) or name.endswith('/'):
            login = name.rstrip('/')
        elif '/' in name:
            login = name.split('/', 1)[0]
        else:
            continue

        if login and '/' not in login:
            logins.add(login)

    return sorted(logins)


def list_user_storage_files(settings, login):
    """
    Lists files and folders in user's personal folder recursively.

    Returns a list of dictionaries with ``name`` (path relative to user's folder), ``size``,
    ``last_modified``, ``etag`` and ``is_dir``.
    """

    client, bucket = get_user_storage_client(settings)
    prefix = user_storage_prefix(login)

    files = []
    folders = set()

    for obj in client.list_objects(bucket, prefix=prefix, recursive=True):

        key = obj.object_name

        if not key or not key.startswith(prefix):
            continue

        relative_key = key[len(prefix):]
        if not relative_key:
            continue

        path_parts = relative_key.rstrip('/').split('/')

        if key.endswith('/') or getattr(obj, 'is_dir', False):
            for index in range(1, len(path_parts) + 1):
                if all(path_parts[:index]):
                    folders.add('/'.join(path_parts[:index]))
            continue

        for index in range(1, len(path_parts)):
            folders.add('/'.join(path_parts[:index]))

        # Service placeholder file is never shown to user.
        if path_parts[-1] == '.empty':
            continue

        last_modified = obj.last_modified
        if isinstance(last_modified, datetime.datetime):
            if last_modified.tzinfo is None:
                last_modified = last_modified.replace(tzinfo=datetime.timezone.utc)
            last_modified = last_modified.astimezone(datetime.timezone.utc).isoformat()
        elif isinstance(last_modified, (int, float)):
            last_modified = datetime.datetime.fromtimestamp(
                last_modified, tz=datetime.timezone.utc).isoformat()
        elif last_modified is not None and hasattr(last_modified, 'isoformat'):
            last_modified = last_modified.isoformat()

        files.append({
            'name': relative_key,
            'size': int(obj.size or 0),
            'last_modified': last_modified,
            'etag': obj.etag or '',
            'is_dir': False,
        })

    folder_stats = {}

    for file in files:
        folder_parts = file['name'].split('/')[:-1]
        for index in range(1, len(folder_parts) + 1):
            folder_name = '/'.join(folder_parts[:index])
            stats = folder_stats.setdefault(
                folder_name, {'size': 0, 'last_modified': None})
            stats['size'] += file['size']
            last_modified = file['last_modified']
            if last_modified and (
                stats['last_modified'] is None or
                last_modified > stats['last_modified']):
                stats['last_modified'] = last_modified

    for folder_name in folders:
        stats = folder_stats.get(
            folder_name, {'size': 0, 'last_modified': None})
        files.append({
            'name': folder_name,
            'size': stats['size'],
            'last_modified': stats['last_modified'],
            'etag': '',
            'is_dir': True,
        })

    files.sort(key=lambda item: item['name'])

    return files


def sanitize_user_storage_upload_path(path):
    """
    Validates relative path of uploaded file, preserving nested folders.
    """

    if not isinstance(path, str) or not path:
        raise ValueError('File name is required.')

    path = path.replace('\\', '/').strip('/')

    if not path or '\x00' in path:
        raise ValueError(f'Invalid file path: {path!r}')

    return validate_user_storage_name(path)


def read_upload_part(file_obj, size):
    """
    Reads exactly ``size`` bytes from stream (unless EOF is reached).
    """

    chunks = []
    remaining = size

    while remaining > 0:
        chunk = file_obj.read(remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)

    return b''.join(chunks)


def upload_multipart(client, bucket, key, file_obj, size, content_type):
    """
    Uploads large file using S3 multipart upload.

    Completion response is handled regardless of whether S3 returns ETag in response body
    (some S3-compatible storages return an empty ETag, which breaks minio's response parser).
    """

    metadata = {'Content-Type': content_type}
    upload_id = client._new_multipart_upload(bucket, key, metadata)

    try:
        uploaded_parts = []
        part_number = 1
        remaining = size

        while remaining > 0:
            current_size = min(UPLOAD_PART_SIZE, remaining)
            part_data = read_upload_part(file_obj, current_size)

            if len(part_data) != current_size:
                raise ValueError(
                    f'Could not read {current_size} bytes of file '
                    f'(got {len(part_data)}, remaining {remaining}).')

            etag, _ = client._do_put_object(
                bucket,
                key,
                part_data,
                len(part_data),
                upload_id,
                part_number,
                metadata=metadata)

            uploaded_parts.append(
                UploadPart(
                    bucket,
                    key,
                    upload_id,
                    part_number,
                    etag,
                    None,
                    len(part_data)))

            remaining -= current_size
            part_number += 1

        completion_data = marshal_complete_multipart(uploaded_parts)
        headers = {
            'Content-Length': len(completion_data),
            'Content-Type': 'application/xml',
            'Content-Md5': get_md5_base64digest(completion_data),
        }

        client._url_open(
            'POST',
            bucket_name=bucket,
            object_name=key,
            query={'uploadId': upload_id},
            headers=headers,
            body=completion_data,
            content_sha256=get_sha256_hexdigest(completion_data))

    except Exception:
        try:
            client._remove_incomplete_upload(bucket, key, upload_id)
        except Exception:
            pass
        raise


def upload_user_storage_file(
        settings, login, filename, file_obj, content_type=None, relative_path=None,
        client=None, bucket=None):
    """
    Uploads file stream into user's personal folder in the bucket.

    If ``relative_path`` is provided, folder structure is preserved.
    Pass an existing ``client``/``bucket`` pair to reuse S3 connections across files.
    Returns uploaded file name (relative to user's folder).
    """

    if relative_path is not None:
        name = sanitize_user_storage_upload_path(relative_path)
    else:
        name = sanitize_user_storage_filename(filename)

    key = user_storage_object_key(login, name)

    if client is None or bucket is None:
        client, bucket = get_user_storage_client(settings)

    try:
        file_obj.seek(0)
        file_obj.seek(0, os.SEEK_END)
        size = file_obj.tell()
        file_obj.seek(0)
    except (AttributeError, OSError):
        data = file_obj.read()
        file_obj = io.BytesIO(data)
        size = len(data)

    if not content_type or not str(content_type).strip():
        content_type = mimetypes.guess_type(name)[0] or 'application/octet-stream'

    if size > UPLOAD_PART_SIZE:
        upload_multipart(client, bucket, key, file_obj, size, content_type)
    else:
        client.put_object(bucket, key, file_obj, size, content_type=content_type)

    return name


def delete_user_storage_entries(settings, login, names=None, directories=None):
    """
    Deletes files and folders (recursively) from user's personal folder in the bucket.
    """

    names = names or []
    directories = directories or []

    if not names and not directories:
        raise ValueError('No files selected.')

    keys = {user_storage_object_key(login, name) for name in names}
    folder_prefixes = [
        user_storage_prefix(login) + validate_user_storage_name(name) + '/'
        for name in directories]

    client, bucket = get_user_storage_client(settings)

    for folder_prefix in folder_prefixes:
        for obj in client.list_objects(bucket, prefix=folder_prefix, recursive=True):
            if obj.object_name:
                keys.add(obj.object_name)

    if not keys:
        return []

    errors = list(client.remove_objects(bucket, sorted(keys)))

    if errors:
        error_messages = []
        for error in errors:
            object_name = getattr(error, 'object_name', None) or '?'
            error_message = getattr(error, 'error_message', None) or str(error)
            error_messages.append(f'{object_name}: {error_message}')
        raise RuntimeError('; '.join(error_messages))

    return sorted(keys)


def delete_user_storage_files(settings, login, names):
    """
    Deletes one or several files from user's personal folder in the bucket.
    """

    if not names:
        raise ValueError('No files selected.')

    return delete_user_storage_entries(settings, login, names=names)


def user_storage_is_folder(settings, login, name):
    """
    Checks whether given relative name refers to a folder in user's storage.
    """

    name = validate_user_storage_name(name)
    folder_prefix = user_storage_prefix(login) + name + '/'

    client, bucket = get_user_storage_client(settings)

    for _ in client.list_objects(bucket, prefix=folder_prefix, recursive=True):
        return True

    return False


def create_user_storage_folder_zip(settings, login, name):
    """
    Creates temporary ZIP archive of folder (recursively) from user's storage.

    Returns open temporary file positioned at the beginning.
    """

    name = validate_user_storage_name(name)
    root_prefix = user_storage_prefix(login)
    folder_prefix = root_prefix + name + '/'

    client, bucket = get_user_storage_client(settings)

    archive_file = tempfile.TemporaryFile()

    try:
        with zipfile.ZipFile(archive_file, 'w', zipfile.ZIP_DEFLATED) as zip_file:
            for obj in client.list_objects(bucket, prefix=folder_prefix, recursive=True):

                key = obj.object_name

                if not key or not key.startswith(folder_prefix):
                    continue

                if key.endswith('/') or getattr(obj, 'is_dir', False):
                    continue

                if key.rsplit('/', 1)[-1] == '.empty':
                    continue

                archive_name = key[len(root_prefix):]
                if not archive_name:
                    continue

                s3_response = client.get_object(bucket, key)

                try:
                    with zip_file.open(archive_name, 'w') as archive_entry:
                        for chunk in s3_response.stream(64 * 1024):
                            if chunk:
                                archive_entry.write(chunk)
                finally:
                    s3_response.close()
                    s3_response.release_conn()

        archive_file.seek(0)

    except Exception:
        archive_file.close()
        raise

    return archive_file


def stat_user_storage_file(settings, login, name):
    """
    Returns S3 object statistics for a file from user's personal storage folder.
    """

    key = user_storage_object_key(login, name)

    client, bucket = get_user_storage_client(settings)

    return client.stat_object(bucket, key)


def open_user_storage_file(settings, login, name, offset = None, length = None, object_stat = None):
    """
    Opens file from user's personal folder in the bucket for reading.

    When ``offset`` and ``length`` are given, only that byte range is fetched
    (used to serve HTTP Range requests for in-browser media playback/seeking).
    ``object_stat`` may be passed if it has already been fetched.

    Returns tuple (response_stream, object_stat, object_key).
    """

    key = user_storage_object_key(login, name)

    client, bucket = get_user_storage_client(settings)

    if object_stat is None:
        object_stat = client.stat_object(bucket, key)

    if offset is not None and length is not None:
        response = client.get_partial_object(bucket, key, offset = offset, length = length)
    else:
        response = client.get_object(bucket, key)

    return response, object_stat, key


def _user_storage_link_secret(settings):
    secret = settings.get('secret')
    if not secret:
        raise ValueError('Application secret is not configured.')

    return str(secret).encode('utf-8')


def _base64url_encode(data):
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode('ascii')


def _base64url_decode(value):
    if not isinstance(value, str) or not value:
        raise ValueError('Invalid public link.')

    padding = '=' * (-len(value) % 4)

    try:
        return base64.urlsafe_b64decode(value + padding)
    except Exception:
        raise ValueError('Invalid public link.')


def create_user_storage_public_token(settings, user_id, login, name):
    """
    Creates a signed token for public access to a file from user's personal storage.
    """

    name = validate_user_storage_name(name)

    payload = json.dumps(
        {
            'user_id': int(user_id),
            'login': login,
            'name': name },
        ensure_ascii = False,
        separators = (',', ':')).encode('utf-8')

    signature = hmac.new(
        _user_storage_link_secret(settings),
        payload,
        hashlib.sha256).digest()

    return f'{_base64url_encode(payload)}.{_base64url_encode(signature)}'


def parse_user_storage_public_token(settings, token):
    """
    Verifies signed public access token and returns tuple (user_id, login, name).
    """

    if not isinstance(token, str) or '.' not in token:
        raise ValueError('Invalid public link.')

    payload_part, signature_part = token.split('.', 1)

    payload = _base64url_decode(payload_part)
    signature = _base64url_decode(signature_part)

    expected_signature = hmac.new(
        _user_storage_link_secret(settings),
        payload,
        hashlib.sha256).digest()

    if not hmac.compare_digest(signature, expected_signature):
        raise ValueError('Invalid public link.')

    try:
        data = json.loads(payload.decode('utf-8'))
    except (UnicodeDecodeError, ValueError):
        raise ValueError('Invalid public link.')

    if not isinstance(data, dict):
        raise ValueError('Invalid public link.')

    user_id = data.get('user_id')
    login = data.get('login')
    name = data.get('name')

    if (
        not isinstance(user_id, int) or
        not isinstance(login, str) or not login or
        not isinstance(name, str)
    ):
        raise ValueError('Invalid public link.')

    validate_user_storage_name(name)

    return user_id, login, name
