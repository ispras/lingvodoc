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
    SHARED_ASR_STORAGE_LOGIN,
    delete_user_storage_entries,
    get_or_create_user_storage_public_link_token,
    get_user_storage_client,
    is_shared_asr_storage_name,
    list_user_storage_files,
    list_user_storage_logins,
    list_user_storage_public_links,
    move_user_storage_entries,
    rename_user_storage_entry,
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


class UserStoragePublicLink(graphene.ObjectType):
    name = graphene.String()
    link = graphene.String()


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


def get_storage_owner_user(info, user, login=None, allow_shared=False):
    """
    Resolves storage owner for read/download/public link operations.

    Regular users can only access their own storage, and (when ``allow_shared`` is set)
    the shared speech recognition datasets storage; administrator (user.id == 1)
    can access storage of any user by login.
    """

    if not login or login == user.login:
        return user

    if user.id != 1 and not (allow_shared and login == SHARED_ASR_STORAGE_LOGIN):
        raise ResponseError(message='Not enough permissions to access another user storage.')

    owner = DBSession.query(User).filter_by(login=login).first()
    if owner is None or not owner.login:
        raise ResponseError(message=f'User {login!r} not found.')

    return owner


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


def resolve_user_storage(info, login=None):
    """
    Returns list of files in personal storage folder.

    Administrator can pass ``login`` to list storage of another user. Any authenticated
    user can list the shared speech recognition datasets subfolders.
    """

    user = get_authenticated_user(info)
    if not user:
        raise ResponseError(message='not authenticated')

    owner = get_storage_owner_user(info, user, login, allow_shared=True)

    try:
        files = list_user_storage_files(
            info.context.request.registry.settings, owner.login)

    except Exception as exception:
        log.warning(
            'Failed to list user storage for user %s: %s',
            owner.login, exception)
        raise ResponseError(message=f'Failed to list user storage: {exception}')

    if owner.id != user.id and user.id != 1:
        files = [
            file for file in files
            if is_shared_asr_storage_name(owner.login, file.get('name'))]

    return [UserStorageFile(**file) for file in files]


def resolve_user_storage_owners(info):
    """
    Returns logins of users that have personal storage folders.

    For administrator returns all storage owners including own login; for other users
    returns only own login.
    """

    user = get_authenticated_user(info)
    if not user or not user.login:
        raise ResponseError(message='not authenticated')

    if user.id != 1:
        return [user.login]

    try:
        logins = list_user_storage_logins(
            info.context.request.registry.settings)

    except Exception as exception:
        log.warning(
            'Failed to list user storage owners for user %s: %s',
            user.login, exception)
        raise ResponseError(message=f'Failed to list user storages: {exception}')

    if user.login not in logins:
        logins = sorted(logins + [user.login])

    return logins


def resolve_user_storage_public_links(info, login=None):
    """
    Returns recorded public links of user.

    Administrator can pass ``login`` to list public links of another user.
    """

    user = get_authenticated_user(info)
    if not user:
        raise ResponseError(message='not authenticated')

    owner = get_storage_owner_user(info, user, login)

    try:
        links = list_user_storage_public_links(
            info.context.request.registry.settings, owner.login)

    except Exception as exception:
        log.warning(
            'Failed to list public links for user %s: %s',
            owner.login, exception)
        raise ResponseError(message=f'Failed to list public links: {exception}')

    return [
        UserStoragePublicLink(
            name=entry['name'],
            link=info.context.request.route_path(
                'user_storage_public',
                _query={'token': entry['token']}))
        for entry in links]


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


class RenameUserStorageEntry(graphene.Mutation):
    """
    Renames a file or folder in current user's personal folder in S3 bucket.

    ``is_dir`` lets the client specify whether the entry is a folder; when omitted
    the entry type is detected automatically.

    example:
    mutation renameUserStorageEntry($name: String!, $new_name: String!) {
      rename_user_storage_entry(name: $name, new_name: $new_name) {
        triumph
        message
        new_name
      }
    }
    """

    class Arguments:
        name = graphene.String(required=True)
        new_name = graphene.String(required=True)
        is_dir = graphene.Boolean()

    triumph = graphene.Boolean()
    message = graphene.String()
    new_name = graphene.String()

    @staticmethod
    def mutate(root, info, name=None, new_name=None, is_dir=None, **args):

        user = require_active_user(info, 'rename')

        try:
            renamed = rename_user_storage_entry(
                info.context.request.registry.settings,
                user.login,
                name,
                new_name,
                is_dir=is_dir)

        except ValueError as exception:
            raise ResponseError(message=str(exception))

        except Exception as exception:
            log.warning(
                'Failed to rename %r to %r in user storage for user %s: %s',
                name, new_name, user.login, exception)
            raise ResponseError(message=f'Failed to rename file: {exception}')

        return RenameUserStorageEntry(
            triumph=True,
            message=f'Renamed {name} to {renamed}.',
            new_name=renamed)


class MoveUserStorageEntries(graphene.Mutation):
    """
    Moves files and folders into a folder of current user's personal storage.

    Missing target folder and its nested folders are created implicitly.
    Names nested inside selected folders are skipped to avoid double moves.

    example:
    mutation moveUserStorageEntries(
        $names: [String]!, $directories: [String], $target_dir: String!,
        $reassign_public_links: Boolean) {
      move_user_storage_entries(
          names: $names, directories: $directories, target_dir: $target_dir,
          reassign_public_links: $reassign_public_links) {
        triumph
        message
        moved_names
        reassigned_links {
          name
          link
        }
      }
    }
    """

    class Arguments:
        names = graphene.List(graphene.String, required=True)
        directories = graphene.List(graphene.String)
        target_dir = graphene.String(required=True)
        reassign_public_links = graphene.Boolean()

    triumph = graphene.Boolean()
    message = graphene.String()
    moved_names = graphene.List(graphene.String)
    reassigned_links = graphene.List(UserStoragePublicLink)

    @staticmethod
    def mutate(
            root, info, names=None, directories=None, target_dir=None,
            reassign_public_links=None, **args):

        user = require_active_user(info, 'move')

        try:
            moved, reassigned = move_user_storage_entries(
                info.context.request.registry.settings,
                user.login,
                names=names,
                directories=directories,
                target_dir=target_dir,
                reassign_public_links=bool(reassign_public_links))

        except ValueError as exception:
            raise ResponseError(message=str(exception))

        except Exception as exception:
            log.warning(
                'Failed to move files %r, %r in user storage for user %s: %s',
                names, directories, user.login, exception)
            raise ResponseError(message=f'Failed to move files: {exception}')

        moved_names = [new_name for _, new_name in moved]
        message = (
            f'Files moved: {len(moved_names)}.'
            if moved_names else
            'No files moved.')

        if reassigned:
            message += f' Public links reassigned: {len(reassigned)}.'

        return MoveUserStorageEntries(
            triumph=True,
            message=message,
            moved_names=moved_names,
            reassigned_links=[
                UserStoragePublicLink(
                    name=new_name,
                    link=info.context.request.route_path(
                        'user_storage_public',
                        _query={'token': token}))
                for token, _, new_name in reassigned])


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

    Administrator can pass ``login`` to create a public link to another user's file.
    """

    class Arguments:
        name = graphene.String(required=True)
        login = graphene.String()

    triumph = graphene.Boolean()
    message = graphene.String()
    link = graphene.String()

    @staticmethod
    def mutate(root, info, name=None, login=None, **args):

        user = require_active_user(info, 'create public link for')
        owner = get_storage_owner_user(info, user, login)
        settings = info.context.request.registry.settings

        try:
            validate_user_storage_name(name)
        except ValueError as exception:
            raise ResponseError(message=str(exception))

        try:
            if user_storage_is_folder(settings, owner.login, name):
                raise ResponseError(message='Cannot create public link for a folder.')

            client, bucket = get_user_storage_client(settings)
            client.stat_object(bucket, user_storage_object_key(owner.login, name))

        except ResponseError:
            raise

        except NoSuchKey:
            raise ResponseError(message='File not found.')

        except Exception as exception:
            log.warning(
                'Failed to check file %r in user storage for user %s: %s',
                name, owner.login, exception)
            raise ResponseError(message=f'Failed to create public link: {exception}')

        try:
            token, created = get_or_create_user_storage_public_link_token(
                settings,
                owner.id,
                owner.login,
                name)
            link = info.context.request.route_path(
                'user_storage_public',
                _query={'token': token})

        except Exception as exception:
            log.warning(
                'Failed to create public link for file %r for user %s: %s',
                name, owner.login, exception)
            raise ResponseError(message=f'Failed to create public link: {exception}')

        return CreateUserStoragePublicLink(
            triumph=True,
            message=(
                f'Public link created for {name}.'
                if created else
                f'Public link already exists for {name}.'),
            link=link)
