import logging

import graphene
from graphene.types import Scalar
from graphql.language import ast

from lingvodoc.models import (
    Client,
    DBSession,
    User)

from lingvodoc.schema.gql_holders import ResponseError

from lingvodoc.utils.user_storage import (
    list_user_storage_files,
    user_storage_exists)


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


def get_authenticated_user(info):

    client_id = getattr(info.context, 'client_id', None)
    if not client_id:
        return None

    client = DBSession.query(Client).filter_by(id=client_id).first()
    if not client:
        return None

    return DBSession.query(User).filter_by(id=client.user_id).first()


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
