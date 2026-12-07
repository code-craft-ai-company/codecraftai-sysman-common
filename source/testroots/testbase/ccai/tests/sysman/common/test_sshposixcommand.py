"""
    Tests for :mod:`ccai.sysman.common.sshposixcommand` (W12 P3): the
    command line and channel text of the POSIX SSH runners.

    The shell tests run the line the way an SSH server does (``<shell> -c
    <line>`` with the channel text on stdin) in every POSIX shell found:
    sh, bash, dash and zsh (macOS's login shell).
"""

import base64
import os
import shutil
import subprocess
import sys
import threading

from ccai import testbase

from ccai.errors.exceptions import SemanticError, SkipError
from ccai.interfaces.icommandrunner import SecretArg

from ccai.sysman.common.sshposixcommand import (
    GNU_BASE64_DECODE,
    PORTABLE_BASE64_DECODE,
    SECRET_VARIABLE_PREFIX,
    posix_channel_stdin,
    posix_command_line,
)


SECRETS = ["pa ss'\"$x`y`\n\n", "", "ünï", "-n"]

# Prints its argv and stdin (repr), the working directory and CCAI_P3, and
# exits with status 3.
PROGRAM = (
    "import os, sys; data = sys.stdin.buffer.read(); "
    "print(repr(sys.argv[1:])); print(repr(data)); print(os.getcwd()); "
    "print(os.environ.get('CCAI_P3')); sys.exit(3)"
)


def _line(args, **kwargs):
    options = {"env": None, "cwd": None, "elevated": False, "sudo_path": "/usr/bin/sudo"}
    options.update(kwargs)
    rtnval = posix_command_line(args=args, **options)
    return rtnval


def _shells():
    """
        :returns: The POSIX shells on this host, by path.
    """
    if os.name != "posix":
        raise SkipError("The remote shell line checks need a POSIX host.")
    found = []
    for name in ("sh", "bash", "dash", "zsh"):
        path = shutil.which(name)
        if path is not None and os.path.realpath(path) not in [os.path.realpath(p) for p in found]:
            found.append(path)
    if shutil.which("base64") is None or len(found) == 0:
        raise SkipError("The remote shell line checks need a shell and 'base64'.")
    return found


def test_channel_text_is_none_without_secrets_or_stdin():
    testbase.assert_equal(posix_channel_stdin(secret_values=[], stdin=None), None)
    return


def test_channel_text_holds_secret_lines_then_the_payload():
    text = posix_channel_stdin(secret_values=[SecretArg("a b"), SecretArg("")], stdin="hello\n")
    lines = text.split("\n")
    testbase.assert_equal(base64.b64decode(lines[0]), b"a b")
    testbase.assert_equal(base64.b64decode(lines[1]), b"")
    testbase.assert_equal(lines[2], "hello")
    return


def test_bytes_payload_is_sent_as_base64():
    text = posix_channel_stdin(secret_values=[], stdin=b"\x00\xff")
    testbase.assert_equal(base64.b64decode(text), b"\x00\xff")
    return


def test_command_line_never_holds_a_secret_value():
    args = ["tool", SecretArg("hunter2-secret"), "--flag"]
    line = _line(args, env={"A": "1"}, cwd="/var/tmp", elevated=True)
    testbase.assert_true("hunter2-secret" not in line)
    testbase.assert_true('"${}0"'.format(SECRET_VARIABLE_PREFIX) in line)
    testbase.assert_true(line.endswith("/usr/bin/sudo -n tool \"${}0\" --flag".format(SECRET_VARIABLE_PREFIX)))
    return


def test_env_cwd_and_command_are_chained_and_quoted():
    line = _line(["echo", "it's"], env={"NAME": "a b;c"}, cwd="/tmp/x y")
    testbase.assert_equal(line, "export NAME='a b;c' && cd '/tmp/x y' && echo 'it'\"'\"'s'")
    return


def test_sudo_keeps_the_environment_only_when_asked_and_env_is_given():
    testbase.assert_true(_line(["id"], env={"A": "1"}, elevated=True).endswith("/usr/bin/sudo -n id"))
    line = _line(["id"], env={"A": "1", "B_2": "x"}, elevated=True, sudo_preserve_env=True)
    testbase.assert_true(line.endswith("/usr/bin/sudo -n --preserve-env=A,B_2 id"))
    line = _line(["id"], env=None, elevated=True, sudo_preserve_env=True)
    testbase.assert_true(line.endswith("/usr/bin/sudo -n id"))
    line = _line(["id"], env={}, elevated=True, sudo_preserve_env=True)
    testbase.assert_true(line.endswith("/usr/bin/sudo -n id"))
    return


def test_stdin_from_devnull_only_without_a_payload_pipe():
    testbase.assert_equal(_line(["cat"], stdin_from_devnull=True), "cat < /dev/null")
    testbase.assert_equal(_line(["cat"], elevated=True, stdin_from_devnull=True), "/usr/bin/sudo -n cat < /dev/null")
    line = _line(["cat"], decode_base64_stdin=True, stdin_from_devnull=True)
    testbase.assert_equal(line, GNU_BASE64_DECODE + " | cat")
    return


def test_decoder_command_is_the_one_given():
    testbase.assert_true(_line(["cat"], decode_base64_stdin=True).startswith(GNU_BASE64_DECODE + " | "))
    line = _line(["cat"], decode_base64_stdin=True, base64_decode=PORTABLE_BASE64_DECODE)
    testbase.assert_true(line.startswith(PORTABLE_BASE64_DECODE + " | "))
    return


def test_environment_names_that_are_not_shell_names_are_refused():
    for bad_name in ("A;rm -rf /", "1ABC", "", "A B", "A=B", "é"):
        raised = None
        try:
            _line(["true"], env={bad_name: "hidden-value"})
        except SemanticError as err:
            raised = err
        testbase.assert_true(raised is not None, "accepted %r" % bad_name)
        testbase.assert_true("hidden-value" not in str(raised))
    return


def _run_in_shell(shell_path, args, stdin, base64_decode):
    line = posix_command_line(args=args, env={"CCAI_P3": "v 'x'"}, cwd="/", elevated=False, sudo_path="sudo",
                              decode_base64_stdin=isinstance(stdin, bytes), base64_decode=base64_decode)
    channel_text = posix_channel_stdin(secret_values=[arg for arg in args if isinstance(arg, SecretArg)],
                                       stdin=stdin)
    for secret in SECRETS:
        if len(secret) > 2:
            testbase.assert_true(secret not in line)
    proc_input = channel_text.encode("utf-8") if channel_text is not None else b""
    proc = subprocess.run([shell_path, "-c", line], input=proc_input, capture_output=True, timeout=60)
    return proc


def test_every_shell_gives_the_command_the_exact_secrets_and_bytes():
    """
        Run as an SSH server runs it, the line gives the program the exact
        SecretArg values (trailing newlines, quotes, empty, non-ASCII, a
        leading dash) as argv and the exact bytes on stdin, and keeps its
        exit status.
    """
    decoders = [PORTABLE_BASE64_DECODE]
    if sys.platform.startswith("linux"):
        decoders.append(GNU_BASE64_DECODE)
    args = [sys.executable, "-c", PROGRAM, SecretArg(SECRETS[0]), "plain", SecretArg(SECRETS[1]),
            SecretArg(SECRETS[2]), SecretArg(SECRETS[3])]
    expected_argv = [SECRETS[0], "plain", SECRETS[1], SECRETS[2], SECRETS[3]]
    payload = b"\x00\xff\r\nbin"
    for shell_path in _shells():
        for decoder in decoders:
            proc = _run_in_shell(shell_path, args, payload, decoder)
            lines = proc.stdout.decode("utf-8").splitlines()
            context = "%s with %s: %r" % (shell_path, decoder, proc.stderr)
            testbase.assert_equal(proc.returncode, 3, context)
            testbase.assert_equal(lines[0], repr(expected_argv), context)
            testbase.assert_equal(lines[1], repr(payload), context)
            testbase.assert_equal(lines[2], "/", context)
            testbase.assert_equal(lines[3], "v 'x'", context)
    return


def test_every_shell_gives_a_devnull_command_end_of_file_on_an_open_stdin():
    """
        With ``stdin_from_devnull`` the command does not wait for the channel
        (left open here as SshAgent leaves it when there is no stdin).
    """
    line = posix_command_line(args=[sys.executable, "-c", "import sys; print(len(sys.stdin.read()))"], env=None,
                              cwd=None, elevated=False, sudo_path="sudo", stdin_from_devnull=True)
    for shell_path in _shells():
        proc = subprocess.Popen([shell_path, "-c", line], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        # The stdin pipe stays open while the output is read; the timer ends a
        # command that waits on it.
        killer = threading.Timer(60, proc.kill)
        killer.start()
        try:
            stdout = proc.stdout.read()
            status = proc.wait()
        finally:
            killer.cancel()
            proc.stdin.close()
            proc.stdout.close()
        testbase.assert_equal(status, 0, shell_path)
        testbase.assert_equal(stdout.strip(), b"0", shell_path)
    return


def test_every_shell_passes_text_stdin_unchanged_and_no_stdin_as_empty():
    args = [sys.executable, "-c", PROGRAM]
    for shell_path in _shells():
        proc = _run_in_shell(shell_path, args, "line one\nlïne two", GNU_BASE64_DECODE)
        lines = proc.stdout.decode("utf-8").splitlines()
        testbase.assert_equal(lines[1], repr("line one\nlïne two".encode("utf-8")), shell_path)

        proc = _run_in_shell(shell_path, args, None, GNU_BASE64_DECODE)
        lines = proc.stdout.decode("utf-8").splitlines()
        testbase.assert_equal(lines[1], repr(b""), shell_path)
    return
