import logging
import mimetypes
import os
from urllib.parse import quote

from minio.error import (
    MinioError,
    NoSuchKey)

from pyramid.httpexceptions import (
    HTTPBadRequest,
    HTTPForbidden,
    HTTPInternalServerError,
    HTTPNotFound,
    HTTPRequestRangeNotSatisfiable,
    HTTPUnauthorized)
from pyramid.response import Response
from pyramid.security import authenticated_userid
from pyramid.view import view_config

from lingvodoc.models import (
    DBSession,
    User)
from lingvodoc.utils.user_storage import (
    SHARED_ASR_STORAGE_LOGIN,
    create_user_storage_folder_zip,
    is_shared_asr_storage_name,
    open_user_storage_file,
    parse_user_storage_public_token,
    resolve_user_storage_public_link,
    stat_user_storage_file,
    user_storage_is_folder,
    validate_user_storage_name)
from lingvodoc.views.v2.utils import get_user_by_client_id


log = logging.getLogger(__name__)

ACTIVE_CONTENT_TYPES = {
    'application/javascript',
    'application/x-javascript',
    'application/xhtml+xml',
    'application/xml',
    'image/svg+xml',
    'text/html',
    'text/javascript',
    'text/xml',
}


def is_truthy_param(value):
    return (
        value is not None and
        str(value).strip().lower() not in ('0', 'false', 'no', 'off'))


def get_file_content_type(object_stat, filename):
    content_type = getattr(object_stat, 'content_type', None)
    guessed_type = mimetypes.guess_type(filename)[0]

    base_type = (content_type or '').split(';')[0].strip().lower()
    if (not content_type or base_type == 'application/octet-stream') and guessed_type:
        return guessed_type

    return content_type or guessed_type or 'application/octet-stream'


def is_inline_content_allowed(content_type):
    return content_type.split(';')[0].strip().lower() not in ACTIVE_CONTENT_TYPES


def get_byte_range(request, size):
    """
    Parses the request ``Range`` header for a file of the given size.

    Returns ``None`` if no usable range was requested (serve the whole file),
    ``False`` if the requested range cannot be satisfied (respond with 416),
    or a ``(start, end)`` tuple of inclusive byte offsets (respond with 206).
    """

    if not size or size <= 0:
        return None

    requested_range = request.range

    if requested_range is None:
        return None

    byte_range = requested_range.range_for_length(size)

    if byte_range is None:
        return False

    start, stop = byte_range
    return start, stop - 1


def create_range_not_satisfiable_response(object_stat):
    response = HTTPRequestRangeNotSatisfiable(
        json_body={'error': 'Requested range not satisfiable.'})
    size = getattr(object_stat, 'size', None)

    if size is not None:
        response.headers['Content-Range'] = f'bytes */{size}'

    return response


def set_content_disposition(response, filename, inline = False):
    ascii_filename = (
        filename.encode('ascii', 'ignore').decode('ascii')
            .replace('"', '').replace('\r', '').replace('\n', '')) or 'file'

    disposition = 'inline' if inline else 'attachment'

    response.headers['Content-Disposition'] = (
        f'{disposition}; filename="{ascii_filename}"; '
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


def create_file_response(s3_response, object_stat, filename, inline = False, byte_range = None):

    def file_stream():

        try:
            for chunk in s3_response.stream(64 * 1024):
                if chunk:
                    yield chunk
        finally:
            s3_response.close()
            s3_response.release_conn()

    # For downloads use a non-renderable MIME type: Firefox ignores the
    # attachment disposition (and the download attribute) for PDFs and opens
    # them in a new tab, even for application/octet-stream; application/x-download
    # forces saving the file in Firefox while Chrome still downloads it normally.
    content_type = (
        get_file_content_type(object_stat, filename)
        if inline else
        'application/x-download')
    size = getattr(object_stat, 'size', None)

    if byte_range is not None:
        start, end = byte_range
        response = Response(
            app_iter=file_stream(),
            content_type=content_type,
            status=206)
        response.content_length = end - start + 1
        response.headers['Content-Range'] = f'bytes {start}-{end}/{size}'
    else:
        response = Response(
            app_iter=file_stream(),
            content_type=content_type)
        if size is not None:
            response.content_length = size

    response.headers['Accept-Ranges'] = 'bytes'
    set_content_disposition(response, filename, inline = inline)

    return response


@view_config(route_name='user_storage_public', renderer='json', request_method='GET')
def user_storage_public(request):
    """
    Serves a file from user's personal storage by a signed public link.

    By default the file is served inline (for viewing in browser when content type
    allows it); ``?download=1`` forces downloading as an attachment.
    """

    settings = request.registry.settings
    token = request.params.get('token')

    try:
        user_id, login, name = parse_user_storage_public_token(settings, token)
    except ValueError as exception:
        return HTTPBadRequest(json_body={'error': str(exception)})

    user = DBSession.query(User).filter_by(id = user_id, login = login).first()

    if user is None:
        return HTTPNotFound(json_body={'error': 'File not found.'})

    resolved_name = resolve_user_storage_public_link(settings, user.login, token)
    if resolved_name:
        name = resolved_name

    try:
        object_stat = stat_user_storage_file(settings, user.login, name)
        byte_range = get_byte_range(request, getattr(object_stat, 'size', None))

        if byte_range is False:
            return create_range_not_satisfiable_response(object_stat)

        s3_response, _, _ = open_user_storage_file(
            settings,
            user.login,
            name,
            offset = byte_range[0] if byte_range else None,
            length = byte_range[1] - byte_range[0] + 1 if byte_range else None,
            object_stat = object_stat)

    except NoSuchKey:
        return HTTPNotFound(json_body={'error': 'File not found.'})

    except MinioError as exception:
        log.warning(
            'Failed to open public file %r from user storage for user %s: %s',
            name, user.login, exception)
        return HTTPInternalServerError(
            json_body={'error': f'Failed to open file: {exception}'})

    except Exception as exception:
        log.warning(
            'Failed to open public file %r from user storage for user %s: %s',
            name, user.login, exception)
        return HTTPInternalServerError(
            json_body={'error': f'Failed to open file: {exception}'})

    filename = os.path.basename(name)
    content_type = get_file_content_type(object_stat, filename)

    force_download = is_truthy_param(request.params.get('download'))
    inline = not force_download and is_inline_content_allowed(content_type)

    response = create_file_response(
        s3_response,
        object_stat,
        filename,
        inline = inline,
        byte_range = byte_range)
    response.headers['X-Content-Type-Options'] = 'nosniff'

    return response


@view_config(route_name='user_storage_download', renderer='json', request_method='GET')
def user_storage_download(request):
    """
    Downloads a file or a ZIP archive of a folder from personal S3 storage folder.

    Administrator (user.id == 1) can pass ``login`` to download from another user's storage.
    """

    user = get_user_by_client_id(authenticated_userid(request))

    if user is None or (not user.is_active and user.id != 1):
        return HTTPUnauthorized(json_body={'error': 'Authentication required.'})

    login = request.params.get('login')
    shared_storage_only = False

    if login and login != user.login:
        if user.id != 1:
            if login != SHARED_ASR_STORAGE_LOGIN:
                return HTTPForbidden(
                    json_body={'error': 'Not enough permissions to access another user storage.'})

            shared_storage_only = True

        owner = DBSession.query(User).filter_by(login=login).first()
        if owner is None or not owner.login:
            return HTTPNotFound(json_body={'error': 'User not found.'})

    else:
        owner = user

    name = request.params.get('name')

    try:
        validate_user_storage_name(name)
    except ValueError as exception:
        return HTTPBadRequest(json_body={'error': str(exception)})

    if shared_storage_only and not is_shared_asr_storage_name(owner.login, name):
        return HTTPForbidden(
            json_body={'error': 'Not enough permissions to access this user storage path.'})

    settings = request.registry.settings

    try:
        is_folder = user_storage_is_folder(settings, owner.login, name)

    except MinioError as exception:
        log.warning(
            'Failed to access %r in user storage for user %s: %s',
            name, owner.login, exception)
        return HTTPInternalServerError(
            json_body={'error': f'Failed to download file: {exception}'})

    except Exception as exception:
        log.warning(
            'Failed to access %r in user storage for user %s: %s',
            name, owner.login, exception)
        return HTTPInternalServerError(
            json_body={'error': f'Failed to download file: {exception}'})

    if is_folder:
        try:
            archive_file = create_user_storage_folder_zip(
                settings, owner.login, name)

        except MinioError as exception:
            log.warning(
                'Failed to archive folder %r from user storage for user %s: %s',
                name, owner.login, exception)
            return HTTPInternalServerError(
                json_body={'error': f'Failed to download folder: {exception}'})

        except Exception as exception:
            log.warning(
                'Failed to archive folder %r from user storage for user %s: %s',
                name, owner.login, exception)
            return HTTPInternalServerError(
                json_body={'error': f'Failed to download folder: {exception}'})

        archive_name = os.path.basename(name.rstrip('/')) or 'archive'
        return create_zip_response(archive_file, f'{archive_name}.zip')

    try:
        object_stat = stat_user_storage_file(settings, owner.login, name)
        byte_range = get_byte_range(request, getattr(object_stat, 'size', None))

        if byte_range is False:
            return create_range_not_satisfiable_response(object_stat)

        s3_response, _, _ = open_user_storage_file(
            settings,
            owner.login,
            name,
            offset = byte_range[0] if byte_range else None,
            length = byte_range[1] - byte_range[0] + 1 if byte_range else None,
            object_stat = object_stat)

    except NoSuchKey:
        return HTTPNotFound(json_body={'error': 'File not found.'})

    except MinioError as exception:
        log.warning(
            'Failed to download file %r from user storage for user %s: %s',
            name, owner.login, exception)
        return HTTPInternalServerError(
            json_body={'error': f'Failed to download file: {exception}'})

    except Exception as exception:
        log.warning(
            'Failed to download file %r from user storage for user %s: %s',
            name, owner.login, exception)
        return HTTPInternalServerError(
            json_body={'error': f'Failed to download file: {exception}'})

    filename = os.path.basename(name)
    content_type = get_file_content_type(object_stat, filename)
    force_download = is_truthy_param(request.params.get('download'))
    inline = (
        is_truthy_param(request.params.get('inline')) and
        not force_download and
        is_inline_content_allowed(content_type))

    response = create_file_response(
        s3_response,
        object_stat,
        filename,
        inline = inline,
        byte_range = byte_range)

    if inline:
        response.headers['X-Content-Type-Options'] = 'nosniff'

    return response
