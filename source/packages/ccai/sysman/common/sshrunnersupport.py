"""
    Shared support for the sysman SSH command runners (W12 P3).

    The Red Hat, Ubuntu, macOS and Windows SSH runners adapt
    codecraftai-interop's ``SshAgent`` to the foundations
    ``ICommandRunner`` protocol.  What they have in common lives here:

    - :data:`SSH_RUNNER_CAPABILITIES`: the optional runner features an
      SshAgent-backed runner delivers.
    - :func:`classify_ssh_error`: maps an exception from either interop
      SSH backend (``"paramiko"`` or ``"native"``) to one of the
      ``SSH_ERROR_*`` values, which every package's ``*SshErrorType``
      enum uses as its values.
    - :func:`run_aspects`: the per-run ``AspectsCmd`` that surfaces every
      exit status and honours the caller's timeout.
    - :func:`lossless_output_bytes`: the exact bytes of command output
      that SshAgent decoded.

    The command lines themselves are built by
    :mod:`ccai.sysman.common.sshposixcommand` (POSIX shells) and
    :mod:`ccai.sysman.common.sshpowershellcommand` (Windows).

    This module imports neither codecraftai-interop nor paramiko.  The
    classifier looks the exception classes up in :data:`sys.modules`: an
    exception of a library can only exist once that library has been
    imported, so a library that is not loaded has nothing to match.
"""

import socket
import sys

from typing import Any, Optional

from ccai.aspects.aspectscmd import AspectsCmd
from ccai.interfaces.icommandrunner import RunnerCapabilities


#: The optional foundations runner features an SshAgent-backed runner
#: delivers: stdin and SecretArg values travel on the exec channel (never
#: on the command line SshAgent logs), bytes stdin is sent as base64 text
#: and decoded on the target, and raw stdout is recovered from SshAgent's
#: lossless decoding.  ``SshAgent.run_cmd`` hands back the output only
#: when the command has finished, so ``streaming_output`` is not declared.
SSH_RUNNER_CAPABILITIES = RunnerCapabilities(
    private_stdin=True,
    binary_stdin=True,
    streaming_output=False,
    secret_args=True,
)

#: The error handler SshAgent decodes command output with when the run
#: aspects come from :func:`run_aspects`.  It keeps every byte that is
#: not valid UTF-8, so encoding the text back with it gives the exact
#: bytes the command wrote.
LOSSLESS_DECODE_ERRORS = "surrogateescape"

#: The run aspects accept every exit status a POSIX command can report.
#: In the default single-call pattern SshAgent does not check the status
#: at all, so Windows statuses above 255 are reported unchanged too.
PERMISSIVE_EXPECTED_STATUS = tuple(range(0, 256))

SSH_ERROR_NETWORK = "network_error"
SSH_ERROR_AUTH = "auth_error"
SSH_ERROR_HOST_KEY = "host_key_error"
SSH_ERROR_TIMEOUT = "timeout_error"
SSH_ERROR_CHANNEL = "channel_error"
SSH_ERROR_UNKNOWN = "unknown_error"

#: The module of codecraftai-interop's SSH exceptions (interop 1.9.0).
INTEROP_SSH_EXCEPTIONS_MODULE = "ccai.interop.protocols.ssh.exceptions"

#: interop's ``paramiko`` backend lets paramiko's exceptions through
#: unchanged, so they are matched too until interop 2.0 drops paramiko.
PARAMIKO_MODULE = "paramiko"
PARAMIKO_BUFFERED_PIPE_MODULE = "paramiko.buffered_pipe"

# Phrases of paramiko's SSHException messages about an untrusted host key
# (RejectPolicy, a changed key); interop's native backend raises
# SshHostKeyError for the same cases.
_PARAMIKO_HOST_KEY_PHRASES = ("known_hosts", "host key")


def _loaded_class(module_name: str, class_name: str) -> Optional[type]:
    """
        :returns: The class ``class_name`` of the module ``module_name`` when
                  that module is loaded, otherwise None.  Nothing is imported.
    """
    rtnval = None
    module = sys.modules.get(module_name, None)
    if module is not None:
        candidate = getattr(module, class_name, None)
        if isinstance(candidate, type):
            rtnval = candidate
    return rtnval


def _is_instance(error: BaseException, cls: Optional[type]) -> bool:
    rtnval = cls is not None and isinstance(error, cls)
    return rtnval


def _classify_interop_error(error: BaseException) -> Optional[str]:
    """
        Classifies the SSH exceptions codecraftai-interop owns (raised by its
        ``native`` backend), most specific first.
    """
    module = INTEROP_SSH_EXCEPTIONS_MODULE
    rtnval = None
    if _is_instance(error, _loaded_class(module, "SshAuthenticationError")):
        rtnval = SSH_ERROR_AUTH
    elif _is_instance(error, _loaded_class(module, "SshHostKeyError")):
        rtnval = SSH_ERROR_HOST_KEY
    elif _is_instance(error, _loaded_class(module, "SshChannelOpenError")):
        rtnval = SSH_ERROR_CHANNEL
    elif _is_instance(error, _loaded_class(module, "SshTimeout")):
        rtnval = SSH_ERROR_TIMEOUT
    elif _is_instance(error, _loaded_class(module, "SshError")):
        rtnval = SSH_ERROR_NETWORK
    return rtnval


def _classify_paramiko_error(error: BaseException) -> Optional[str]:
    """
        Classifies paramiko's exceptions (interop's ``paramiko`` backend) to
        the same values interop's own exceptions get.
    """
    module = PARAMIKO_MODULE
    rtnval = None
    if _is_instance(error, _loaded_class(module, "AuthenticationException")):
        rtnval = SSH_ERROR_AUTH
    elif _is_instance(error, _loaded_class(module, "BadHostKeyException")):
        rtnval = SSH_ERROR_HOST_KEY
    elif _is_instance(error, _loaded_class(module, "ChannelException")):
        rtnval = SSH_ERROR_CHANNEL
    elif _is_instance(error, _loaded_class(PARAMIKO_BUFFERED_PIPE_MODULE, "PipeTimeout")):
        rtnval = SSH_ERROR_TIMEOUT
    elif _is_instance(error, _loaded_class(module, "SSHException")):
        error_text = str(error).lower()
        if any(phrase in error_text for phrase in _PARAMIKO_HOST_KEY_PHRASES):
            rtnval = SSH_ERROR_HOST_KEY
        else:
            rtnval = SSH_ERROR_NETWORK
    return rtnval


def classify_ssh_error(error: BaseException) -> str:
    """
        Maps an exception that an SSH runner caught from ``SshAgent`` to one
        of the ``SSH_ERROR_*`` values.  Both interop backends classify alike:
        ``SshAuthenticationError`` and paramiko's ``AuthenticationException``
        are both :data:`SSH_ERROR_AUTH`, and so on.

        Order: interop's SSH exceptions, paramiko's, then timeouts
        (:class:`TimeoutError`, :class:`socket.timeout`), other socket
        errors, and last the message text ("host key", "timed out").

        :param error: The exception.

        :returns: One of :data:`SSH_ERROR_NETWORK`, :data:`SSH_ERROR_AUTH`,
                  :data:`SSH_ERROR_HOST_KEY`, :data:`SSH_ERROR_TIMEOUT`,
                  :data:`SSH_ERROR_CHANNEL` or :data:`SSH_ERROR_UNKNOWN`.
    """
    rtnval = _classify_interop_error(error)

    if rtnval is None:
        rtnval = _classify_paramiko_error(error)

    if rtnval is None:
        if isinstance(error, (socket.timeout, TimeoutError)):
            rtnval = SSH_ERROR_TIMEOUT
        elif isinstance(error, socket.error):
            rtnval = SSH_ERROR_NETWORK

    if rtnval is None:
        error_text = str(error).lower()
        if "host key" in error_text:
            rtnval = SSH_ERROR_HOST_KEY
        elif "timed out" in error_text or "timeout" in error_text:
            rtnval = SSH_ERROR_TIMEOUT
        else:
            rtnval = SSH_ERROR_UNKNOWN

    return rtnval


def run_aspects(
    *,
    base_aspects: Optional[Any],
    completion_timeout: float,
    aspects_cmd_cls: type = AspectsCmd,
) -> Any:
    """
        Builds the ``AspectsCmd`` an SSH runner passes to ``SshAgent.run_cmd``:
        every exit status is accepted (the runner reports it in its result
        instead of raising), the completion timeout is the caller's, and the
        output is decoded losslessly (:data:`LOSSLESS_DECODE_ERRORS`) so raw
        bytes can be recovered.  The other settings come from
        ``base_aspects`` when one is given.

        :param base_aspects: The runner's configured aspects, or None.
        :param completion_timeout: The completion timeout in seconds.
        :param aspects_cmd_cls: The class to build (``AspectsCmd``; the same
                                class as ``ccai.interop.aspects.AspectsCmd``).

        :returns: A new aspects object.
    """
    if base_aspects is None:
        rtnval = aspects_cmd_cls(
            expected_status=PERMISSIVE_EXPECTED_STATUS,
            completion_timeout=completion_timeout,
        )
        return rtnval

    rtnval = aspects_cmd_cls(
        expected_status=PERMISSIVE_EXPECTED_STATUS,
        user=getattr(base_aspects, "user", None),
        pty_params=getattr(base_aspects, "pty_params", None),
        action_pattern=getattr(base_aspects, "action_pattern"),
        completion_timeout=completion_timeout,
        completion_interval=getattr(base_aspects, "completion_interval"),
        connection_timeout=getattr(base_aspects, "connection_timeout"),
        connection_interval=getattr(base_aspects, "connection_interval"),
        inactivity_timeout=getattr(base_aspects, "inactivity_timeout"),
        inactivity_interval=getattr(base_aspects, "inactivity_interval"),
        monitor_delay=getattr(base_aspects, "monitor_delay"),
        logging_pattern=getattr(base_aspects, "logging_pattern"),
        retry_logging_interval=getattr(base_aspects, "retry_logging_interval"),
        allowed_error_codes=getattr(base_aspects, "allowed_error_codes"),
        allowed_connection_exceptions=getattr(base_aspects, "allowed_connection_exceptions"),
    )
    return rtnval


def lossless_output_bytes(text: Optional[str]) -> bytes:
    """
        :param text: Command output as SshAgent returned it (decoded with
                     :data:`LOSSLESS_DECODE_ERRORS`), or None.

        :returns: The exact bytes the command wrote.
    """
    rtnval = b""
    if text is not None:
        rtnval = text.encode("utf-8", LOSSLESS_DECODE_ERRORS)
    return rtnval


__all__ = [
    "INTEROP_SSH_EXCEPTIONS_MODULE",
    "LOSSLESS_DECODE_ERRORS",
    "PARAMIKO_BUFFERED_PIPE_MODULE",
    "PARAMIKO_MODULE",
    "PERMISSIVE_EXPECTED_STATUS",
    "SSH_ERROR_AUTH",
    "SSH_ERROR_CHANNEL",
    "SSH_ERROR_HOST_KEY",
    "SSH_ERROR_NETWORK",
    "SSH_ERROR_TIMEOUT",
    "SSH_ERROR_UNKNOWN",
    "SSH_RUNNER_CAPABILITIES",
    "classify_ssh_error",
    "lossless_output_bytes",
    "run_aspects",
]
