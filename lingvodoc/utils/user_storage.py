"""
Helpers for accessing personal user storage in an S3 bucket.

The personal storage bucket (``s3://lingvodoc`` by default) contains a subfolder for each
user, named exactly after the user's login (case-sensitive, no lowercasing).
"""

import logging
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

        last_modified = obj.last_modified
        if last_modified is not None and hasattr(last_modified, 'isoformat'):
            last_modified = last_modified.isoformat()

        files.append({
            'name': key[len(prefix):],
            'size': int(obj.size or 0),
            'last_modified': last_modified,
            'etag': obj.etag or '',
        })

    files.sort(key=lambda file: file['name'])

    return files
