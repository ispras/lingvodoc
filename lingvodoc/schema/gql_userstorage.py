import logging

import graphene
from graphene.types import Scalar
from graphql.language import ast
from minio.error import NoSuchKey

from lingvodoc.models import (
    Client,
    DBSession,
    User)

from lingvodoc.schema.gql_holders import (
    ResponseError,
    Upload)

from lingvodoc.utils.user_storage import (
    create_user_storage_public_token,
    delete_user_storage_entries,
    get_user_storage_client,
    list_user_storage_files,
    upload_user_storage_file,
    user_storage_exists,
    user_storage_is_folder,
    user_storage_object_key,
    validate_user_storage_name)


log = logging.getLogger(__name__)


class BigInt(Scalar):
    """
    GraphQL scalar for values which can exceed 32-bit signed integer range (e.g. file sizes).
    """

    @staticmethod
    def serialize(value):
        return int(value)

    @staticmethod
    def parse_value(value):
        return int(value)

    @staticmethod
    def parse_literal(node):
        if isinstance(node, ast.IntValue):
            return int(node.value)
        return None


class UserStorageFile(graphene.ObjectType):
    name = graphene.String()
    size = BigInt()
    last_modified = graphene.String()
    etag = graphene.String()
    is_dir = graphene.Boolean()


def get_authenticated_user(info):

    client_id = getattr(info.context, 'client_id', None)
    if not client_id:
        return None

    client = DBSession.query(Client).filter_by(id=client_id).first()
    if not client:
        return None

    return DBSession.query(User).filter_by(id=client.user_id).first()


def require_active_user(info, action):
    """
    Returns currently authenticated active user or raises ResponseError.
    """

    user = get_authenticated_user(info)
    if not user or not user.login:
        raise ResponseError(message='not authenticated')

    if not user.is_active and user.id != 1:
        raise ResponseError(
            message=f'Inactive non-administrator users can\'t {action} files.')

    return user


def extract_uploaded_files(info, args=None):
    """
    Extracts multipart uploaded files from GraphQL request.
    """

    request = info.context.request
    post = getattr(request, 'POST', None)
    uploaded = []

    if post is not None:
        file_keys = [
            field_name for field_name in post.keys()
            if isinstance(field_name, str) and field_name.isdigit()]
        file_keys.sort(key=int)
        uploaded = [post.pop(field_name) for field_name in file_keys]

    if uploaded:
        return uploaded

    args = args or {}

    files_arg = args.get('files')
    if files_arg:
        uploaded = [
            item for item in files_arg
            if item is not None and hasattr(item, 'file')]
        if uploaded:
            return uploaded

    return []


def resolve_has_user_storage(info):
    """
    Checks if personal storage subfolder exists for currently authenticated user.

    Matching is case-sensitive: user login is used as is, without lowercasing.
    """

    user = get_authenticated_user(info)
    if not user or not user.login:
        return False

    try:
        return user_storage_exists(
            info.context.request.registry.settings, user.login)

    except Exception as exception:
        log.warning(
            'Failed to check user storage for user %s: %s',
            user.login, exception)
        return False


def resolve_user_storage(info):
    """
    Returns list of files in personal storage folder of currently authenticated user.
    """

    user = get_authenticated_user(info)
    if not user:
        raise ResponseError(message='not authenticated')

    try:
        files = list_user_storage_files(
            info.context.request.registry.settings, user.login)

    except Exception as exception:
        log.warning(
            'Failed to list user storage for user %s: %s',
            user.login, exception)
        raise ResponseError(message=f'Failed to list user storage: {exception}')

    return [UserStorageFile(**file) for file in files]


class UploadUserStorageFiles(graphene.Mutation):
    """
    Uploads one or several files from local host into current user's personal folder in S3 bucket.

    To upload a single file, pass a one-element list in ``files``.

    example:
    mutation uploadUserStorageFiles($files: [Upload]) {
      upload_user_storage_files(files: $files) {
        triumph
        message
        uploaded_names
      }
    }
    """

    class Arguments:
        files = graphene.List(Upload)
        paths = graphene.List(graphene.String)

    triumph = graphene.Boolean()
    message = graphene.String()
    uploaded_names = graphene.List(graphene.String)

    @staticmethod
    def mutate(root, info, files=None, paths=None, **args):

        user = require_active_user(info, 'upload')

        multiparts = extract_uploaded_files(info, {'files': files})
        if not multiparts:
            raise ResponseError(message='Files not found.')

        paths = paths or []
        settings = info.context.request.registry.settings
        uploaded_names = []
        errors = []

        try:
            client, bucket = get_user_storage_client(settings)

        except Exception as exception:
            log.warning(
                'Failed to initialize user storage client for user %s: %s',
                user.login, exception)
            return UploadUserStorageFiles(
                triumph=False,
                message=f'Errors: {exception}',
                uploaded_names=[])

        for index, multipart in enumerate(multiparts):

            filename = getattr(multipart, 'filename', None)
            file_obj = getattr(multipart, 'file', None)
            relative_path = (
                paths[index]
                if index < len(paths) and paths[index]
                else None)

            if file_obj is None:
                errors.append(f'{filename or "file"}: file data not found.')
                continue

            content_type = getattr(multipart, 'type', None)

            try:
                uploaded_name = upload_user_storage_file(
                    settings,
                    user.login,
                    filename,
                    file_obj,
                    content_type=content_type,
                    relative_path=relative_path,
                    client=client,
                    bucket=bucket)
                uploaded_names.append(uploaded_name)

            except ValueError as exception:
                errors.append(f'{relative_path or filename}: {exception}')

            except Exception as exception:
                log.warning(
                    'Failed to upload file %r to user storage for user %s: %s',
                    relative_path or filename, user.login, exception)
                errors.append(f'{relative_path or filename}: {exception}')

            finally:
                # Release multipart temp file descriptor as soon as the file is stored.
                try:
                    file_obj.close()
                except Exception:
                    pass

        if errors:
            return UploadUserStorageFiles(
                triumph=False,
                message=(
                    f'Uploaded files: {len(uploaded_names)}. '
                    f'Errors: ' + '; '.join(errors)),
                uploaded_names=uploaded_names)

        return UploadUserStorageFiles(
            triumph=True,
            message=f'Files uploaded: {len(uploaded_names)}.',
            uploaded_names=uploaded_names)


class DeleteUserStorageFiles(graphene.Mutation):
    """
    Deletes one or several files from current user's personal folder in S3 bucket.

    example:
    mutation deleteUserStorageFiles($names: [String]!) {
      delete_user_storage_files(names: $names) {
        triumph
        message
      }
    }
    """

    class Arguments:
        names = graphene.List(graphene.String, required=True)
        directories = graphene.List(graphene.String)

    triumph = graphene.Boolean()
    message = graphene.String()

    @staticmethod
    def mutate(root, info, names=None, directories=None, **args):

        user = require_active_user(info, 'delete')

        if not names and not directories:
            raise ResponseError(message='No files selected.')

        try:
            delete_user_storage_entries(
                info.context.request.registry.settings,
                user.login,
                names=names,
                directories=directories)

        except ValueError as exception:
            raise ResponseError(message=str(exception))

        except Exception as exception:
            log.warning(
                'Failed to delete files from user storage for user %s: %s',
                user.login, exception)
            raise ResponseError(message=f'Failed to delete files: {exception}')

        return DeleteUserStorageFiles(
            triumph=True,
            message=f'Files deleted: {len(names or []) + len(directories or [])}.')


class CreateUserStoragePublicLink(graphene.Mutation):
    """
    Creates a public link to a file from current user's personal folder in S3 bucket.

    The link doesn't require authentication: opening it serves the file inline for viewing,
    ``?download=1`` forces downloading as an attachment.

    example:
    mutation createUserStoragePublicLink($name: String!) {
      create_user_storage_public_link(name: $name) {
        triumph
        message
        link
      }
    }
    """

    class Arguments:
        name = graphene.String(required=True)

    triumph = graphene.Boolean()
    message = graphene.String()
    link = graphene.String()

    @staticmethod
    def mutate(root, info, name=None, **args):

        user = require_active_user(info, 'create public link for')
        settings = info.context.request.registry.settings

        try:
            validate_user_storage_name(name)
        except ValueError as exception:
            raise ResponseError(message=str(exception))

        try:
            if user_storage_is_folder(settings, user.login, name):
                raise ResponseError(message='Cannot create public link for a folder.')

            client, bucket = get_user_storage_client(settings)
            client.stat_object(bucket, user_storage_object_key(user.login, name))

        except ResponseError:
            raise

        except NoSuchKey:
            raise ResponseError(message='File not found.')

        except Exception as exception:
            log.warning(
                'Failed to check file %r in user storage for user %s: %s',
                name, user.login, exception)
            raise ResponseError(message=f'Failed to create public link: {exception}')

        try:
            token = create_user_storage_public_token(
                settings,
                user.id,
                user.login,
                name)
            link = info.context.request.route_path(
                'user_storage_public',
                _query={'token': token})

        except Exception as exception:
            log.warning(
                'Failed to create public link for file %r for user %s: %s',
                name, user.login, exception)
            raise ResponseError(message=f'Failed to create public link: {exception}')

        return CreateUserStoragePublicLink(
            triumph=True,
            message=f'Public link created for {name}.',
            link=link)
