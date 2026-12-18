import logging
import os
from urllib.parse import quote

from minio.error import (
    MinioError,
    NoSuchKey)

from pyramid.httpexceptions import (
    HTTPBadRequest,
    HTTPInternalServerError,
    HTTPNotFound,
    HTTPUnauthorized)
from pyramid.response import Response
from pyramid.security import authenticated_userid
from pyramid.view import view_config

from lingvodoc.utils.user_storage import (
    create_user_storage_folder_zip,
    open_user_storage_file,
    user_storage_is_folder,
    validate_user_storage_name)
from lingvodoc.views.v2.utils import get_user_by_client_id


log = logging.getLogger(__name__)


def set_content_disposition(response, filename):
    ascii_filename = (
        filename.encode('ascii', 'ignore').decode('ascii')
            .replace('"', '').replace('\r', '').replace('\n', '')) or 'file'

    response.headers['Content-Disposition'] = (
        f'attachment; filename="{ascii_filename}"; '
        f"filename*=UTF-8''{quote(filename, safe='')}")


def create_zip_response(archive_file, filename):
    archive_file.seek(0, os.SEEK_END)
    archive_size = archive_file.tell()
    archive_file.seek(0)

    def archive_stream():
        try:
            while True:
                chunk = archive_file.read(64 * 1024)
                if not chunk:
                    break
                yield chunk
        finally:
            archive_file.close()

    response = Response(
        app_iter=archive_stream(),
        content_type='application/zip')
    response.content_length = archive_size
    set_content_disposition(response, filename)

    return response


@view_config(route_name='user_storage_download', renderer='json', request_method='GET')
def user_storage_download(request):
    """
    Downloads a file or a ZIP archive of a folder from current user's personal S3 storage folder.
    """

    user = get_user_by_client_id(authenticated_userid(request))

    if user is None or (not user.is_active and user.id != 1):
        return HTTPUnauthorized(json_body={'error': 'Authentication required.'})

    name = request.params.get('name')

    try:
        validate_user_storage_name(name)
    except ValueError as exception:
        return HTTPBadRequest(json_body={'error': str(exception)})

    settings = request.registry.settings

    try:
        is_folder = user_storage_is_folder(settings, user.login, name)

    except MinioError as exception:
        log.warning(
            'Failed to access %r in user storage for user %s: %s',
            name, user.login, exception)
        return HTTPInternalServerError(
            json_body={'error': f'Failed to download file: {exception}'})

    except Exception as exception:
        log.warning(
            'Failed to access %r in user storage for user %s: %s',
            name, user.login, exception)
        return HTTPInternalServerError(
            json_body={'error': f'Failed to download file: {exception}'})

    if is_folder:
        try:
            archive_file = create_user_storage_folder_zip(
                settings, user.login, name)

        except MinioError as exception:
            log.warning(
                'Failed to archive folder %r from user storage for user %s: %s',
                name, user.login, exception)
            return HTTPInternalServerError(
                json_body={'error': f'Failed to download folder: {exception}'})

        except Exception as exception:
            log.warning(
                'Failed to archive folder %r from user storage for user %s: %s',
                name, user.login, exception)
            return HTTPInternalServerError(
                json_body={'error': f'Failed to download folder: {exception}'})

        archive_name = os.path.basename(name.rstrip('/')) or 'archive'
        return create_zip_response(archive_file, f'{archive_name}.zip')

    try:
        s3_response, object_stat, _ = open_user_storage_file(
            settings,
            user.login,
            name)

    except NoSuchKey:
        return HTTPNotFound(json_body={'error': 'File not found.'})

    except MinioError as exception:
        log.warning(
            'Failed to download file %r from user storage for user %s: %s',
            name, user.login, exception)
        return HTTPInternalServerError(
            json_body={'error': f'Failed to download file: {exception}'})

    except Exception as exception:
        log.warning(
            'Failed to download file %r from user storage for user %s: %s',
            name, user.login, exception)
        return HTTPInternalServerError(
            json_body={'error': f'Failed to download file: {exception}'})

    def file_stream():

        try:
            for chunk in s3_response.stream(64 * 1024):
                if chunk:
                    yield chunk
        finally:
            s3_response.close()
            s3_response.release_conn()

    filename = os.path.basename(name)
    response = Response(
        app_iter=file_stream(),
        content_type=getattr(object_stat, 'content_type', None) or 'application/octet-stream')

    size = getattr(object_stat, 'size', None)
    if size is not None:
        response.content_length = size

    set_content_disposition(response, filename)

    return response
