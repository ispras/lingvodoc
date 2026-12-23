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
from urllib.parse import quote, urlsplit

import minio

from minio.error import NoSuchKey
from minio.definitions import UploadPart
from minio.helpers import (
    get_md5_base64digest,
    get_sha256_hexdigest)
from minio.xml_marshal import marshal_complete_multipart


log = logging.getLogger(__name__)

DEFAULT_USER_STORAGE_BUCKET = 'lingvodoc'
UPLOAD_PART_SIZE = 5 * 1024 * 1024
PUBLIC_LINKS_MANIFEST_PREFIX = '.lingvodoc_user_storage_public_links/'

# Speech recognition datasets in one user's storage are readable by every authenticated
# user, but only the language subfolders of the datasets root are shared.
SHARED_ASR_STORAGE_LOGIN = 'a.aleksanyan'
SHARED_ASR_STORAGE_ROOT = 'asr-datasets'
SHARED_ASR_STORAGE_FOLDERS = ('armenian', 'georgian', 'sakha')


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


def is_shared_asr_storage_name(login, name):
    """
    Checks whether a path belongs to the speech recognition datasets shared with all users.
    """

    if login != SHARED_ASR_STORAGE_LOGIN:
        return False

    try:
        validate_user_storage_name(name)
    except ValueError:
        return False

    parts = name.split('/')
    return (
        len(parts) >= 2 and
        parts[0] == SHARED_ASR_STORAGE_ROOT and
        parts[1] in SHARED_ASR_STORAGE_FOLDERS)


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
            if login == PUBLIC_LINKS_MANIFEST_PREFIX.rstrip('/'):
                continue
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


def _user_storage_prefix_exists(client, bucket, prefix):
    """
    Checks whether there is at least one object under the given key prefix.
    """

    for _ in client.list_objects(bucket, prefix=prefix, recursive=True):
        return True

    return False


def _user_storage_object_exists(client, bucket, key):
    """
    Checks whether an object with the given key exists in the bucket.
    """

    try:
        client.stat_object(bucket, key)
        return True
    except NoSuchKey:
        return False


def _remove_user_storage_keys(client, bucket, keys):
    """
    Removes the given object keys from the bucket, raising an error if any removal fails.
    """

    unique_keys = sorted(set(keys))
    if not unique_keys:
        return []

    errors = list(client.remove_objects(bucket, unique_keys))

    if errors:
        error_messages = []
        for error in errors:
            object_name = getattr(error, 'object_name', None) or '?'
            error_message = getattr(error, 'error_message', None) or str(error)
            error_messages.append(f'{object_name}: {error_message}')
        raise RuntimeError('; '.join(error_messages))

    return unique_keys


def delete_user_storage_entries(settings, login, names=None, directories=None):
    """
    Deletes files and folders (recursively) from user's personal folder in the bucket.

    Recorded public links pointing to deleted files (or files inside deleted folders)
    are removed from the public links manifest.
    """

    names = [validate_user_storage_name(name) for name in (names or [])]
    directories = [validate_user_storage_name(name) for name in (directories or [])]

    if not names and not directories:
        raise ValueError('No files selected.')

    keys = {user_storage_object_key(login, name) for name in names}
    folder_prefixes = [
        user_storage_prefix(login) + name + '/'
        for name in directories]

    client, bucket = get_user_storage_client(settings)

    for folder_prefix in folder_prefixes:
        for obj in client.list_objects(bucket, prefix=folder_prefix, recursive=True):
            if obj.object_name:
                keys.add(obj.object_name)

    if not keys:
        return []

    original_public_links = _load_user_storage_public_links(client, bucket, login)
    updated_public_links = {
        token: link_name
        for token, link_name in original_public_links.items()
        if link_name not in names and not any(
            link_name == directory or link_name.startswith(directory + '/')
            for directory in directories)}

    manifest_saved = False

    if len(updated_public_links) != len(original_public_links):
        try:
            _save_user_storage_public_links(client, bucket, login, updated_public_links)
            manifest_saved = True
        except Exception as exception:
            raise ValueError(
                f'Cannot delete public links for selected files: {exception}')

    try:
        return _remove_user_storage_keys(client, bucket, keys)
    except Exception:
        if manifest_saved:
            try:
                _save_user_storage_public_links(client, bucket, login, original_public_links)
            except Exception as exception:
                log.warning(
                    'Failed to restore public links manifest for user %s: %s',
                    login, exception)
        raise


def rename_user_storage_entry(
        settings, login, name, new_name, is_dir=None, reassign_public_links=True):
    """
    Renames a file or folder (recursively) in user's personal folder in the bucket.

    ``name`` and ``new_name`` are paths relative to the user's storage folder.
    Folder contents are copied to the new prefix and then removed from the old one.
    When ``reassign_public_links`` is true, recorded public links pointing to the
    renamed file or folder contents are reassigned to the new path.
    Returns the new relative name.
    """

    validate_user_storage_name(name)
    validate_user_storage_name(new_name)

    if name == new_name:
        raise ValueError('New name is the same as the current name.')

    client, bucket = get_user_storage_client(settings)

    old_key = user_storage_object_key(login, name)
    new_key = user_storage_object_key(login, new_name)
    old_prefix = old_key + '/'
    new_prefix = new_key + '/'

    if is_dir is None:
        is_dir = _user_storage_prefix_exists(client, bucket, old_prefix)

    if is_dir:
        if new_name.startswith(name + '/'):
            raise ValueError('Cannot move a folder into itself.')

        objects = [
            obj.object_name
            for obj in client.list_objects(bucket, prefix=old_prefix, recursive=True)
            if obj.object_name and obj.object_name.startswith(old_prefix)]

        if not objects:
            raise ValueError('Folder not found.')

        if (_user_storage_object_exists(client, bucket, new_key) or
                _user_storage_prefix_exists(client, bucket, new_prefix)):
            raise ValueError('A file or folder with the new name already exists.')

        copy_pairs = [
            (source_key, new_prefix + source_key[len(old_prefix):])
            for source_key in objects]

    else:
        if not _user_storage_object_exists(client, bucket, old_key):
            raise ValueError('File not found.')

        if (_user_storage_object_exists(client, bucket, new_key) or
                _user_storage_prefix_exists(client, bucket, new_prefix)):
            raise ValueError('A file or folder with the new name already exists.')

        copy_pairs = [(old_key, new_key)]

    original_public_links = None
    manifest_saved = False

    if reassign_public_links:
        try:
            original_public_links = _load_user_storage_public_links(client, bucket, login)
        except Exception as exception:
            raise ValueError(
                f'Cannot check public links for renamed entry: {exception}')

        updated_public_links = dict(original_public_links)
        has_affected_links = False

        if is_dir:
            prefix = name + '/'
            for token, link_name in original_public_links.items():
                if link_name.startswith(prefix):
                    updated_public_links[token] = new_name + link_name[len(name):]
                    has_affected_links = True
        else:
            for token, link_name in original_public_links.items():
                if link_name == name:
                    updated_public_links[token] = new_name
                    has_affected_links = True

        if has_affected_links:
            try:
                _save_user_storage_public_links(
                    client, bucket, login, updated_public_links)
                manifest_saved = True
            except Exception as exception:
                raise ValueError(
                    f'Cannot reassign public links for {name!r}: {exception}')

    copied_keys = []

    try:
        for source_key, destination_key in copy_pairs:
            client.copy_object(
                bucket,
                destination_key,
                f'/{bucket}/{source_key}')
            copied_keys.append(destination_key)
    except Exception:
        try:
            _remove_user_storage_keys(client, bucket, copied_keys)
        except Exception:
            pass
        if manifest_saved:
            try:
                _save_user_storage_public_links(
                    client, bucket, login, original_public_links)
            except Exception as exception:
                log.warning(
                    'Failed to restore public links manifest for user %s: %s',
                    login, exception)
        raise

    _remove_user_storage_keys(
        client, bucket, [source_key for source_key, _ in copy_pairs])

    return new_name


def move_user_storage_entries(
        settings, login, names=None, directories=None, target_dir='',
        reassign_public_links=False):
    """
    Moves files and folders into ``target_dir`` of user's personal folder.

    ``names`` and ``directories`` are paths relative to the user's storage folder.
    ``target_dir`` is a relative folder path; an empty string means the storage root.
    Missing target folders are created implicitly (S3 key prefixes).
    Entries nested inside selected folders are skipped to avoid double moves.
    When ``reassign_public_links`` is true, recorded public links pointing to moved
    files are reassigned to the new paths before the files are moved.
    Returns tuple (moved, reassigned_links), where ``moved`` is a list of
    (old_name, new_name) tuples and ``reassigned_links`` is a list of
    (token, old_name, new_name) tuples.
    """

    names = [validate_user_storage_name(name) for name in (names or [])]
    directories = [validate_user_storage_name(name) for name in (directories or [])]

    if not names and not directories:
        raise ValueError('No files selected.')

    target_dir = (target_dir or '').strip().strip('/')
    if target_dir:
        validate_user_storage_name(target_dir)

    selected_directories = sorted(set(directories))

    def is_inside_selected_directory(name):
        return any(
            name != folder and name.startswith(folder + '/')
            for folder in selected_directories)

    names = sorted({
        name for name in names
        if not is_inside_selected_directory(name) and name not in selected_directories})
    directories = sorted({
        directory for directory in directories
        if not is_inside_selected_directory(directory)})

    moves = []

    for name, is_dir in (
            [(name, False) for name in names] +
            [(directory, True) for directory in directories]):

        base_name = name.rsplit('/', 1)[-1]
        new_name = f'{target_dir}/{base_name}' if target_dir else base_name

        if new_name != name:
            moves.append((name, new_name, is_dir))

    if not moves:
        return [], []

    client, bucket = get_user_storage_client(settings)
    destinations = set()

    for old_name, new_name, is_dir in moves:

        if new_name in destinations:
            raise ValueError(f'Destination name conflicts: {new_name!r}.')
        destinations.add(new_name)

        if is_dir and new_name.startswith(old_name + '/'):
            raise ValueError('Cannot move a folder into itself.')

        old_key = user_storage_object_key(login, old_name)
        new_key = user_storage_object_key(login, new_name)
        new_prefix = new_key + '/'

        if is_dir:
            if not _user_storage_prefix_exists(client, bucket, old_key + '/'):
                raise ValueError(f'Folder not found: {old_name!r}.')
        elif not _user_storage_object_exists(client, bucket, old_key):
            raise ValueError(f'File not found: {old_name!r}.')

        if (_user_storage_object_exists(client, bucket, new_key) or
                _user_storage_prefix_exists(client, bucket, new_prefix)):
            raise ValueError(f'A file or folder already exists: {new_name!r}.')

    reassigned = []
    original_public_links = None
    manifest_saved = False

    if reassign_public_links:
        try:
            original_public_links = _load_user_storage_public_links(client, bucket, login)
        except Exception as exception:
            raise ValueError(
                f'Cannot check public links for moved files: {exception}')

        updated_public_links = dict(original_public_links)

        for old_name, new_name, is_dir in moves:
            if is_dir:
                prefix = old_name + '/'
                for token, link_name in original_public_links.items():
                    if link_name.startswith(prefix):
                        updated_name = new_name + link_name[len(old_name):]
                        updated_public_links[token] = updated_name
                        reassigned.append((token, link_name, updated_name))
            else:
                for token, link_name in original_public_links.items():
                    if link_name == old_name:
                        updated_public_links[token] = new_name
                        reassigned.append((token, link_name, new_name))

        if reassigned:
            try:
                _save_user_storage_public_links(
                    client, bucket, login, updated_public_links)
                manifest_saved = True
            except Exception as exception:
                affected = ', '.join(sorted({old for _, old, _ in reassigned}))
                raise ValueError(
                    f'Cannot reassign public links for files: {affected}. {exception}')

    moved = []

    try:
        for old_name, new_name, is_dir in moves:
            rename_user_storage_entry(
                settings, login, old_name, new_name, is_dir=is_dir,
                reassign_public_links=False)
            moved.append((old_name, new_name))

    except Exception:
        for old_name, new_name in reversed(moved):
            try:
                rename_user_storage_entry(
                    settings, login, new_name, old_name,
                    reassign_public_links=False)
            except Exception:
                pass
        if manifest_saved:
            try:
                _save_user_storage_public_links(
                    client, bucket, login, original_public_links)
            except Exception as exception:
                log.warning(
                    'Failed to restore public links manifest for user %s: %s',
                    login, exception)
        raise

    return moved, reassigned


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


def _public_links_manifest_key(login):
    return PUBLIC_LINKS_MANIFEST_PREFIX + quote(login, safe='') + '.json'


def _load_user_storage_public_links(client, bucket, login):
    """
    Loads token -> file name mapping of recorded public links for user.
    """

    key = _public_links_manifest_key(login)

    try:
        response = client.get_object(bucket, key)
    except NoSuchKey:
        return {}

    try:
        chunks = []
        for chunk in response.stream(64 * 1024):
            if chunk:
                chunks.append(chunk)
    finally:
        response.close()
        response.release_conn()

    try:
        data = json.loads(b''.join(chunks).decode('utf-8'))
    except (UnicodeDecodeError, ValueError):
        raise ValueError('Invalid public links manifest.')

    links = data.get('links') if isinstance(data, dict) else None
    if not isinstance(links, dict):
        raise ValueError('Invalid public links manifest.')

    return {
        token: name
        for token, name in links.items()
        if isinstance(token, str) and isinstance(name, str) and name}


def _save_user_storage_public_links(client, bucket, login, links):
    """
    Saves token -> file name mapping of recorded public links for user.
    """

    data = json.dumps(
        {'links': links},
        ensure_ascii = False,
        sort_keys = True,
        separators = (',', ':')).encode('utf-8')

    client.put_object(
        bucket,
        _public_links_manifest_key(login),
        io.BytesIO(data),
        len(data),
        content_type = 'application/json')


def save_user_storage_public_link(settings, login, token, name):
    """
    Records a created public link token in user's public links manifest.
    """

    client, bucket = get_user_storage_client(settings)
    links = _load_user_storage_public_links(client, bucket, login)
    links[token] = name
    _save_user_storage_public_links(client, bucket, login, links)


def find_user_storage_public_link_token(settings, login, name):
    """
    Returns an existing public link token for the file, or None if there is none.
    """

    client, bucket = get_user_storage_client(settings)
    links = _load_user_storage_public_links(client, bucket, login)

    tokens = sorted(
        token for token, link_name in links.items()
        if link_name == name)

    return tokens[0] if tokens else None


def get_or_create_user_storage_public_link_token(settings, user_id, login, name):
    """
    Returns existing public link token for the file, or creates and records a new one.

    Returns tuple (token, created).
    """

    token = find_user_storage_public_link_token(settings, login, name)

    if token is not None:
        return token, False

    token = create_user_storage_public_token(settings, user_id, login, name)
    save_user_storage_public_link(settings, login, token, name)

    return token, True


def list_user_storage_public_links(settings, login):
    """
    Returns recorded public links of user as list of {'token', 'name'} dictionaries.
    """

    client, bucket = get_user_storage_client(settings)
    links = _load_user_storage_public_links(client, bucket, login)

    return [
        {'token': token, 'name': name}
        for token, name in sorted(links.items(), key=lambda item: (item[1], item[0]))]


def resolve_user_storage_public_link(settings, login, token):
    """
    Returns current file name for a public link token, or None if failed.
    """

    try:
        client, bucket = get_user_storage_client(settings)
        links = _load_user_storage_public_links(client, bucket, login)
    except Exception as exception:
        log.warning(
            'Failed to load public links of user %s: %s', login, exception)
        return None

    return links.get(token)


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
