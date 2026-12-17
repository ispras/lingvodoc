"""
Helpers for accessing personal user storage in an S3 bucket.

The personal storage bucket (``s3://lingvodoc`` by default) contains a subfolder for each
user, named exactly after the user's login (case-sensitive, no lowercasing).
"""

import datetime
import io
import logging
import mimetypes
import os
from urllib.parse import urlsplit

import minio


log = logging.getLogger(__name__)

DEFAULT_USER_STORAGE_BUCKET = 'lingvodoc'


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


def list_user_storage_files(settings, login):
    """
    Lists files in user's personal folder recursively.

    Returns a list of dictionaries with ``name`` (path relative to user's folder), ``size``,
    ``last_modified`` and ``etag``.
    """

    client, bucket = get_user_storage_client(settings)
    prefix = user_storage_prefix(login)

    files = []

    for obj in client.list_objects(bucket, prefix=prefix, recursive=True):

        key = obj.object_name

        if not key or not key.startswith(prefix):
            continue

        # Skip folder markers and directory entries.
        if key.endswith('/') or getattr(obj, 'is_dir', False):
            continue

        relative_name = key[len(prefix):]

        # Service placeholder file is never shown to user.
        if relative_name.rsplit('/', 1)[-1] == '.empty':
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
            'name': relative_name,
            'size': int(obj.size or 0),
            'last_modified': last_modified,
            'etag': obj.etag or '',
        })

    files.sort(key=lambda file: file['name'])

    return files


def upload_user_storage_file(settings, login, filename, file_obj, content_type=None):
    """
    Uploads file stream into user's personal folder in the bucket.

    Returns uploaded file name (relative to user's folder).
    """

    filename = sanitize_user_storage_filename(filename)
    key = user_storage_object_key(login, filename)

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
        content_type = mimetypes.guess_type(filename)[0] or 'application/octet-stream'

    client.put_object(bucket, key, file_obj, size, content_type=content_type)

    return filename


def delete_user_storage_files(settings, login, names):
    """
    Deletes one or several files from user's personal folder in the bucket.
    """

    if not names:
        raise ValueError('No files selected.')

    keys = [user_storage_object_key(login, name) for name in names]

    client, bucket = get_user_storage_client(settings)

    errors = list(client.remove_objects(bucket, keys))

    if errors:
        error_messages = []
        for error in errors:
            object_name = getattr(error, 'object_name', None) or '?'
            error_message = getattr(error, 'error_message', None) or str(error)
            error_messages.append(f'{object_name}: {error_message}')
        raise RuntimeError('; '.join(error_messages))

    return keys


def open_user_storage_file(settings, login, name):
    """
    Opens file from user's personal folder in the bucket for reading.

    Returns tuple (response_stream, object_stat, object_key).
    """

    key = user_storage_object_key(login, name)

    client, bucket = get_user_storage_client(settings)

    object_stat = client.stat_object(bucket, key)
    response = client.get_object(bucket, key)

    return response, object_stat, key
