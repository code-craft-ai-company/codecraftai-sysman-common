"""
    Tests for :mod:`ccai.sysman.common.sshrunnersupport` (W12 P3): the
    capabilities of the SSH runners, the error classifier for both interop
    SSH backends, the per-run aspects and the lossless output bytes.

    The classifier tests put stand-in modules for codecraftai-interop's SSH
    exceptions and for paramiko into :data:`sys.modules` (neither library is
    installed with this package) with the class hierarchy the real ones
    have, and restore :data:`sys.modules` afterwards.
"""

import socket
import sys
import types

from ccai import testbase

from ccai.aspects.aspectscmd import ActionPattern, AspectsCmd

from ccai.sysman.common.sshrunnersupport import (
    INTEROP_SSH_EXCEPTIONS_MODULE,
    LOSSLESS_DECODE_ERRORS,
    OutputStreamRelay,
    PARAMIKO_BUFFERED_PIPE_MODULE,
    PARAMIKO_MODULE,
    PERMISSIVE_EXPECTED_STATUS,
    SSH_ERROR_AUTH,
    SSH_ERROR_CHANNEL,
    SSH_ERROR_HOST_KEY,
    SSH_ERROR_NETWORK,
    SSH_ERROR_TIMEOUT,
    SSH_ERROR_UNKNOWN,
    SSH_RUNNER_CAPABILITIES,
    SSH_STREAMING_RUNNER_CAPABILITIES,
    classify_ssh_error,
    lossless_output_bytes,
    run_aspects,
)


class _StandInModules:
    """
        Installs stand-in modules in :data:`sys.modules` for the duration of
        a ``with`` block and puts back whatever was there before.
    """

    def __init__(self, modules: dict):
        self._modules = modules
        self._saved = {}
        return

    def __enter__(self):
        for name, module in self._modules.items():
            self._saved[name] = sys.modules.get(name, None)
            sys.modules[name] = module
        return self

    def __exit__(self, ex_type, ex_val, ex_tb):
        for name, previous in self._saved.items():
            if previous is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous
        return False


def _interop_exceptions_module() -> types.ModuleType:
    """
        A module with the hierarchy of ``ccai.interop.protocols.ssh.exceptions``.
    """
    module = types.ModuleType(INTEROP_SSH_EXCEPTIONS_MODULE)

    class SshError(Exception):
        pass

    class SshAuthenticationError(SshError):
        pass

    class SshHostKeyError(SshError):
        pass

    class SshChannelOpenError(SshError, ConnectionError):
        pass

    class SshTimeout(SshError, TimeoutError):
        pass

    for cls in (SshError, SshAuthenticationError, SshHostKeyError, SshChannelOpenError, SshTimeout):
        setattr(module, cls.__name__, cls)
    return module


def _paramiko_modules() -> dict:
    """
        Modules with the hierarchy of paramiko's exceptions.
    """
    paramiko_module = types.ModuleType(PARAMIKO_MODULE)
    buffered_pipe_module = types.ModuleType(PARAMIKO_BUFFERED_PIPE_MODULE)

    class SSHException(Exception):
        pass

    class AuthenticationException(SSHException):
        pass

    class BadAuthenticationType(AuthenticationException):
        pass

    class BadHostKeyException(SSHException):
        pass

    class ChannelException(SSHException):
        pass

    class PipeTimeout(IOError):
        pass

    for cls in (SSHException, AuthenticationException, BadAuthenticationType, BadHostKeyException,
                ChannelException):
        setattr(paramiko_module, cls.__name__, cls)
    buffered_pipe_module.PipeTimeout = PipeTimeout
    rtnval = {PARAMIKO_MODULE: paramiko_module, PARAMIKO_BUFFERED_PIPE_MODULE: buffered_pipe_module}
    return rtnval


def test_capabilities_are_private_binary_stdin_and_secret_args_without_streaming():
    testbase.assert_true(SSH_RUNNER_CAPABILITIES.private_stdin)
    testbase.assert_true(SSH_RUNNER_CAPABILITIES.binary_stdin)
    testbase.assert_true(SSH_RUNNER_CAPABILITIES.secret_args)
    testbase.assert_false(SSH_RUNNER_CAPABILITIES.streaming_output)
    return


def test_interop_exceptions_are_classified_most_specific_first():
    """
        SshTimeout is also a TimeoutError and SshChannelOpenError also a
        ConnectionError: both get their own value, not the generic one.
    """
    module = _interop_exceptions_module()
    with _StandInModules({INTEROP_SSH_EXCEPTIONS_MODULE: module}):
        testbase.assert_equal(classify_ssh_error(module.SshAuthenticationError("no")), SSH_ERROR_AUTH)
        testbase.assert_equal(classify_ssh_error(module.SshHostKeyError("changed")), SSH_ERROR_HOST_KEY)
        testbase.assert_equal(classify_ssh_error(module.SshChannelOpenError("refused")), SSH_ERROR_CHANNEL)
        testbase.assert_equal(classify_ssh_error(module.SshTimeout("slow")), SSH_ERROR_TIMEOUT)
        testbase.assert_equal(classify_ssh_error(module.SshError("protocol")), SSH_ERROR_NETWORK)
    return


def test_paramiko_exceptions_get_the_values_of_their_interop_counterparts():
    modules = _paramiko_modules()
    paramiko_module = modules[PARAMIKO_MODULE]
    pipe_module = modules[PARAMIKO_BUFFERED_PIPE_MODULE]
    with _StandInModules(modules):
        testbase.assert_equal(classify_ssh_error(paramiko_module.AuthenticationException("no")), SSH_ERROR_AUTH)
        testbase.assert_equal(classify_ssh_error(paramiko_module.BadAuthenticationType("no")), SSH_ERROR_AUTH)
        testbase.assert_equal(classify_ssh_error(paramiko_module.BadHostKeyException("x")), SSH_ERROR_HOST_KEY)
        testbase.assert_equal(classify_ssh_error(paramiko_module.ChannelException("x")), SSH_ERROR_CHANNEL)
        testbase.assert_equal(classify_ssh_error(pipe_module.PipeTimeout()), SSH_ERROR_TIMEOUT)
        testbase.assert_equal(classify_ssh_error(paramiko_module.SSHException("Error reading SSH protocol banner")),
                              SSH_ERROR_NETWORK)
    return


def test_paramiko_reject_policy_error_is_a_host_key_error():
    """
        paramiko's RejectPolicy raises a plain SSHException; interop's native
        backend raises SshHostKeyError for the same case.
    """
    modules = _paramiko_modules()
    paramiko_module = modules[PARAMIKO_MODULE]
    with _StandInModules(modules):
        error = paramiko_module.SSHException("Server '[127.0.0.1]:2222' not found in known_hosts")
        testbase.assert_equal(classify_ssh_error(error), SSH_ERROR_HOST_KEY)
    return


def test_libraries_that_are_not_loaded_are_not_imported():
    """
        The classifier looks classes up in sys.modules; it never imports
        interop or paramiko itself.
    """
    for name in (INTEROP_SSH_EXCEPTIONS_MODULE, PARAMIKO_MODULE):
        saved = sys.modules.pop(name, None)
        try:
            classify_ssh_error(RuntimeError("anything"))
            testbase.assert_true(name not in sys.modules, "%s was imported" % name)
        finally:
            if saved is not None:
                sys.modules[name] = saved
    return


def test_generic_errors_fall_back_to_timeouts_sockets_and_text():
    testbase.assert_equal(classify_ssh_error(socket.timeout()), SSH_ERROR_TIMEOUT)
    testbase.assert_equal(classify_ssh_error(TimeoutError("late")), SSH_ERROR_TIMEOUT)
    testbase.assert_equal(classify_ssh_error(ConnectionRefusedError()), SSH_ERROR_NETWORK)
    testbase.assert_equal(classify_ssh_error(OSError("unreachable")), SSH_ERROR_NETWORK)
    testbase.assert_equal(classify_ssh_error(RuntimeError("Host key verification failed")), SSH_ERROR_HOST_KEY)
    testbase.assert_equal(classify_ssh_error(RuntimeError("operation timed out")), SSH_ERROR_TIMEOUT)
    testbase.assert_equal(classify_ssh_error(RuntimeError("something else")), SSH_ERROR_UNKNOWN)
    return


def test_run_aspects_without_base_accept_every_status_and_decode_losslessly():
    aspects = run_aspects(base_aspects=None, completion_timeout=12.5)
    testbase.assert_true(isinstance(aspects, AspectsCmd))
    testbase.assert_equal(aspects.expected_status, PERMISSIVE_EXPECTED_STATUS)
    testbase.assert_equal(aspects.completion_timeout, 12.5)
    testbase.assert_equal(aspects.decode_errors, LOSSLESS_DECODE_ERRORS)
    return


def test_run_aspects_keep_the_base_settings_but_not_its_status_timeout_or_decoding():
    base = AspectsCmd(expected_status=0, action_pattern=ActionPattern.DO_UNTIL_SUCCESS, completion_timeout=999,
                      completion_interval=0.25, connection_timeout=7, inactivity_timeout=11, decode_errors="strict")
    aspects = run_aspects(base_aspects=base, completion_timeout=30)
    testbase.assert_equal(aspects.action_pattern, ActionPattern.DO_UNTIL_SUCCESS)
    testbase.assert_equal(aspects.completion_interval, 0.25)
    testbase.assert_equal(aspects.connection_timeout, 7)
    testbase.assert_equal(aspects.inactivity_timeout, 11)
    testbase.assert_equal(aspects.completion_timeout, 30)
    testbase.assert_equal(aspects.expected_status, PERMISSIVE_EXPECTED_STATUS)
    testbase.assert_equal(aspects.decode_errors, LOSSLESS_DECODE_ERRORS)
    return


def test_lossless_output_bytes_recover_bytes_that_are_not_utf8():
    raw = b"ok \xff\xfe\x00 \xc3\xa9"
    text = raw.decode("utf-8", LOSSLESS_DECODE_ERRORS)
    testbase.assert_equal(lossless_output_bytes(text), raw)
    testbase.assert_equal(lossless_output_bytes(None), b"")
    return


# ----------------------------------------------------------------------
# Streaming (interop 2.1.0 run_cmd on_output / on_error)
# ----------------------------------------------------------------------
def test_streaming_capabilities_add_only_streaming_output():
    testbase.assert_false(SSH_RUNNER_CAPABILITIES.streaming_output)
    testbase.assert_true(SSH_STREAMING_RUNNER_CAPABILITIES.streaming_output)
    for name in ("private_stdin", "binary_stdin", "secret_args"):
        testbase.assert_equal(getattr(SSH_STREAMING_RUNNER_CAPABILITIES, name), getattr(SSH_RUNNER_CAPABILITIES, name))
    return


def test_relay_passes_only_the_given_callbacks_and_utf8_chunks_unchanged():
    out = []
    relay = OutputStreamRelay(out.append, None)
    kwargs = relay.run_cmd_kwargs()
    testbase.assert_equal(sorted(kwargs), ["on_output"])
    kwargs["on_output"]("caf\u00e9 ")
    kwargs["on_output"]("a\udcffb")
    relay.finish()
    testbase.assert_equal(out, ["caf\u00e9 ", "a\udcffb"])
    testbase.assert_equal(OutputStreamRelay(None, None).run_cmd_kwargs(), {})
    return


def test_relay_redecodes_chunks_in_the_output_encoding_keeping_split_characters_whole():
    """
        cp850 bytes reach SshAgent as lossless UTF-8 text; the relay decodes
        them in cp850, and a multi-byte encoding split between two chunks
        (UTF-16-LE here) is delivered whole.
    """
    err = []
    relay = OutputStreamRelay(None, err.append, output_encoding="cp850")
    forward = relay.run_cmd_kwargs()["on_error"]
    forward("\u00e9".encode("cp850").decode("utf-8", LOSSLESS_DECODE_ERRORS))
    testbase.assert_equal(err, ["\u00e9"])

    out = []
    relay = OutputStreamRelay(out.append, None, output_encoding="utf-16-le")
    forward = relay.run_cmd_kwargs()["on_output"]
    data = "h\u00e9".encode("utf-16-le")
    forward(data[:3].decode("utf-8", LOSSLESS_DECODE_ERRORS))
    forward(data[3:].decode("utf-8", LOSSLESS_DECODE_ERRORS))
    relay.finish()
    testbase.assert_equal("".join(out), "h\u00e9")
    return


def test_relay_recognises_the_exception_a_callback_raised():
    class CallbackStop(Exception):
        pass

    def on_output(text):
        raise CallbackStop(text)

    relay = OutputStreamRelay(on_output, None)
    raised = None
    try:
        relay.run_cmd_kwargs()["on_output"]("x")
    except CallbackStop as xcpt:
        raised = xcpt
    testbase.assert_true(relay.is_callback_error(raised))
    testbase.assert_false(relay.is_callback_error(RuntimeError("transport")))
    return
