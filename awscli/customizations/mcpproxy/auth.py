# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License"). You
# may not use this file except in compliance with the License. A copy of
# the License is located at
#
#     http://aws.amazon.com/apache2.0/
#
# or in the "license" file accompanying this file. This file is
# distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF
# ANY KIND, either express or implied. See the License for the specific
# language governing permissions and limitations under the License.
"""Credential resolution and SigV4 signing for ``aws mcp-proxy``.

Credentials come from the same chain the rest of the AWS CLI uses
(environment, shared config/credentials files, SSO, ``aws login``,
``credential_process``, assume-role, container and instance roles), with
the CLI's assume-role JSON cache wired in.
"""

import logging
import os
import threading

import botocore.session
from botocore.auth import SigV4Auth

from awscli.customizations.assumerole import inject_assume_role_provider_cache

LOG = logging.getLogger(__name__)

# Headers set by SigV4 signing; user supplied headers may not override them.
RESERVED_HEADERS = frozenset(
    {'authorization', 'date', 'x-amz-date', 'x-amz-security-token'}
)


class NoCredentialsError(Exception):
    def __init__(self, profile):
        self.profile = profile
        where = f"profile '{profile}'" if profile else 'the default chain'
        super().__init__(
            f'Unable to locate AWS credentials for {where}. Configure '
            'credentials (for example with "aws login" or "aws configure"), '
            'or pass --skip-auth to send unsigned requests.'
        )


def create_session(profile, user_agent_name, user_agent_version):
    """Create a botocore session configured the way the AWS CLI does."""
    session = botocore.session.Session(profile=profile)
    session.user_agent_name = user_agent_name
    session.user_agent_version = user_agent_version
    inject_assume_role_provider_cache(session)
    return session


class ProfileCredentials:
    """Resolves and caches credentials for a single profile.

    The resolved credentials object is reused across requests so that
    refreshable credentials (SSO, ``aws login``, assume-role,
    ``credential_process`` with an expiration) refresh through botocore's
    normal mechanisms instead of re-running providers on every request.

    The underlying session is rebuilt when the shared config or
    credentials file changes on disk, or after the endpoint rejects the
    credentials (see :meth:`invalidate`), so that account switches and
    re-authentication are picked up without restarting the proxy.
    """

    def __init__(self, profile, session_factory, initial_session=None):
        self.profile = profile
        self._session_factory = session_factory
        self._lock = threading.Lock()
        self._session = initial_session
        self._credentials = None
        self._file_state = self._read_file_state(initial_session)

    @property
    def region(self):
        with self._lock:
            session = self._get_session()
        return session.get_config_variable('region') or None

    def invalidate(self):
        with self._lock:
            LOG.debug(
                'Discarding cached credentials for profile %s', self.profile
            )
            self._session = None
            self._credentials = None

    def get_frozen_credentials(self):
        """Return frozen credentials, or ``None`` if none are configured."""
        with self._lock:
            session = self._get_session()
            if self._credentials is None:
                self._credentials = session.get_credentials()
            credentials = self._credentials
        if credentials is None:
            return None
        frozen = credentials.get_frozen_credentials()
        if not frozen.access_key or not frozen.secret_key:
            return None
        return frozen

    def _get_session(self):
        if self._session is not None and self._files_changed():
            LOG.debug(
                'AWS config files changed, reloading profile %s', self.profile
            )
            self._session = None
            self._credentials = None
        if self._session is None:
            self._session = self._session_factory(self.profile)
            self._file_state = self._read_file_state(self._session)
        return self._session

    def _files_changed(self):
        return self._read_file_state(self._session) != self._file_state

    @staticmethod
    def _read_file_state(session):
        if session is None:
            return None
        state = []
        for var in ('config_file', 'credentials_file'):
            path = os.path.expanduser(session.get_config_variable(var) or '')
            try:
                stat = os.stat(path)
                state.append((path, stat.st_mtime_ns, stat.st_size))
            except OSError:
                state.append((path, None, None))
        return tuple(state)


class RequestSigner:
    """Signs ``AWSRequest`` objects with SigV4 for a profile."""

    def __init__(self, credentials, service, region, skip_auth=False):
        self.credentials = credentials
        self._service = service
        self._region = region
        self._skip_auth = skip_auth

    def sign(self, request):
        frozen = self.credentials.get_frozen_credentials()
        if frozen is None:
            if self._skip_auth:
                LOG.debug('No credentials found, sending unsigned request')
                return
            raise NoCredentialsError(self.credentials.profile)
        # Hop-by-hop headers are not part of the server's canonical request.
        if 'Connection' in request.headers:
            del request.headers['Connection']
        SigV4Auth(frozen, self._service, self._region).add_auth(request)
