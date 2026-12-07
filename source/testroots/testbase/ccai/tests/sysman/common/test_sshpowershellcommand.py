"""
    Tests for :mod:`ccai.sysman.common.sshpowershellcommand` (W12 P3): the
    exec command, runner script and channel text of the Windows SSH runner.

    The PowerShell tests run the exec command the way an SSH server does:
    on Windows through ``cmd.exe /c`` (Windows OpenSSH's default shell),
    elsewhere through ``/bin/sh -c`` with ``pwsh`` (installed on the
    GitHub Linux and macOS runners).  They are skipped when no PowerShell
    is found.
"""

import ast
import base64
import ctypes
import hashlib
import os
import shutil
import subprocess
import sys

from ccai import testbase

from ccai.errors.exceptions import SemanticError, SkipError
from ccai.interfaces.icommandrunner import SecretArg

from ccai.sysman.common.sshpowershellcommand import (
    ELEVATION_REQUIRED_MARKER,
    ELEVATION_REQUIRED_STATUS,
    is_elevation_refusal,
    powershell_channel_stdin,
    powershell_command_line,
    powershell_runner_script,
)


SECRETS = ["pa ss'\"$x`y`\n\n", "", "\u00fcn\u00ef", 'back\\\\"slash\\']

# Prints its argv and stdin (ascii(), so the output is ASCII whatever the
# program's output encoding: cp1252 on Windows), the working directory and
# CCAI_P3, and exits with status 3.
PROGRAM = (
    "import os, sys; data = sys.stdin.buffer.read(); "
    "print(ascii(sys.argv[1:])); print(ascii(data)); print(ascii(os.getcwd())); "
    "print(ascii(os.environ.get('CCAI_P3'))); sys.exit(3)"
)


def _powershell_path():
    """
        :returns: The PowerShell to run the script with: Windows PowerShell on
                  Windows (what Windows OpenSSH targets have), pwsh elsewhere.
    """
    names = ("powershell", "pwsh") if os.name == "nt" else ("pwsh",)
    for name in names:
        path = shutil.which(name)
        if path is not None:
            return path
    raise SkipError("The PowerShell runner script checks need PowerShell (powershell.exe or pwsh).")


def _run(args, *, stdin=None, env=None, cwd=None, elevated=False, check_elevation=True, console_prefix=""):
    """
        Runs one command as the Windows SSH runner would, through the shell an
        SSH server uses on this platform.

        :returns: (exit status, stdout bytes, stderr text).
    """
    powershell_path = _powershell_path()
    command_line = powershell_command_line(powershell_path=powershell_path)
    script = powershell_runner_script(args=args, env=env, cwd=cwd, elevated=elevated,
                                      check_elevation=check_elevation, has_stdin=stdin is not None)
    channel_text = powershell_channel_stdin(script=script,
                                            secret_values=[arg for arg in args if isinstance(arg, SecretArg)],
                                            stdin=stdin)
    for secret in SECRETS:
        if len(secret) > 2:
            testbase.assert_true(secret not in command_line)
    if os.name == "nt":
        proc = subprocess.run(console_prefix + command_line, shell=True, input=channel_text.encode("ascii"),
                              capture_output=True, timeout=180)
    else:
        proc = subprocess.run(["/bin/sh", "-c", command_line], input=channel_text.encode("ascii"),
                              capture_output=True, timeout=180)
    rtnval = (proc.returncode, proc.stdout, proc.stderr.decode("utf-8", "replace"))
    return rtnval


def test_exec_command_holds_nothing_of_the_command():
    line = powershell_command_line()
    testbase.assert_true(line.startswith("powershell.exe -NoLogo -NoProfile -NonInteractive -EncodedCommand "))
    encoded = line.rsplit(" ", 1)[1]
    testbase.assert_true(all(ch.isalnum() or ch in "+/=" for ch in encoded))
    testbase.assert_equal(powershell_command_line(), line)
    return


def test_powershell_path_with_a_space_is_quoted():
    line = powershell_command_line(powershell_path="C:\\Program Files\\PowerShell\\7\\pwsh.exe")
    testbase.assert_true(line.startswith('"C:\\Program Files\\PowerShell\\7\\pwsh.exe" -NoLogo '))
    return


def test_script_reads_secrets_from_the_channel_and_quotes_literals():
    script = powershell_runner_script(args=["tool.exe", SecretArg("hunter2-secret"), "it\u2019s 'x'"],
                                      env={"K'": "v\u2018"}, cwd="C:\\o'k", elevated=False)
    testbase.assert_true("hunter2-secret" not in script)
    testbase.assert_true("$ccaiSecrets[0]" in script)
    testbase.assert_true("'it\u2019\u2019s ''x'''" in script)
    testbase.assert_true("EnvironmentVariables['K'''] = 'v\u2018\u2018'" in script)
    testbase.assert_true("WorkingDirectory = 'C:\\o''k'" in script)
    return


def test_elevation_check_only_when_elevated_and_not_skipped():
    plain = powershell_runner_script(args=["a"], env=None, cwd=None, elevated=False)
    checked = powershell_runner_script(args=["a"], env=None, cwd=None, elevated=True)
    skipped = powershell_runner_script(args=["a"], env=None, cwd=None, elevated=True, check_elevation=False)
    testbase.assert_true("IsInRole" not in plain)
    testbase.assert_true("IsInRole" in checked)
    testbase.assert_true("exit {}".format(ELEVATION_REQUIRED_STATUS) in checked)
    testbase.assert_true("IsInRole" not in skipped)
    return


def test_payload_is_read_only_when_there_is_one():
    without = powershell_runner_script(args=["a"], env=None, cwd=None, elevated=False, has_stdin=False)
    with_stdin = powershell_runner_script(args=["a"], env=None, cwd=None, elevated=False, has_stdin=True)
    testbase.assert_true("ReadToEnd" not in without)
    testbase.assert_true("ReadToEnd" in with_stdin)
    return


def test_channel_text_is_script_then_secrets_then_payload_all_ascii():
    text = powershell_channel_stdin(script="Write-Output 1", secret_values=[SecretArg("s\u00e9")],
                                    stdin="t\u00e9xt")
    lines = text.split("\n")
    testbase.assert_equal(base64.b64decode(lines[0]).decode("utf-8"), "Write-Output 1")
    testbase.assert_equal(base64.b64decode(lines[1]).decode("utf-8"), "s\u00e9")
    testbase.assert_equal(base64.b64decode(lines[2]), "t\u00e9xt".encode("utf-8"))
    text.encode("ascii")
    text = powershell_channel_stdin(script="x", secret_values=[], stdin="t\u00e9xt", stdin_encoding="cp1252")
    testbase.assert_equal(base64.b64decode(text.split("\n")[1]), b"t\xe9xt")
    return


def test_empty_argv_and_unusable_environment_names_are_refused():
    for bad in ({"args": []}, {"env": {"": "v"}}, {"env": {"A=B": "v"}}, {"env": {"A\0": "v"}}):
        options = {"args": ["a"], "env": None, "cwd": None, "elevated": False}
        options.update(bad)
        raised = None
        try:
            powershell_runner_script(**options)
        except SemanticError as err:
            raised = err
        testbase.assert_true(raised is not None, "accepted %r" % (bad,))
    return


def test_elevation_refusal_needs_both_status_and_marker():
    testbase.assert_true(is_elevation_refusal(740, "x\n" + ELEVATION_REQUIRED_MARKER + "\r\n"))
    testbase.assert_false(is_elevation_refusal(740, "The requested operation requires elevation."))
    testbase.assert_false(is_elevation_refusal(1, ELEVATION_REQUIRED_MARKER))
    testbase.assert_false(is_elevation_refusal(740, None))
    return


def test_powershell_gives_the_program_exact_argv_bytes_cwd_and_env():
    """
        Run through PowerShell, the program gets the exact argv (quotes,
        backslashes, empty strings, non-ASCII, SecretArg values), the exact
        stdin bytes, the working directory and the variables, and its exit
        status is the command's.
    """
    workdir = os.path.realpath(os.path.dirname(sys.executable))
    args = [sys.executable, "-c", PROGRAM, SecretArg(SECRETS[0]), "plain", "", 'a "q" \u2019b \\',
            SecretArg(SECRETS[1]), SecretArg(SECRETS[2]), SecretArg(SECRETS[3]), "tr\\\\"]
    expected_argv = [SECRETS[0], "plain", "", 'a "q" \u2019b \\', SECRETS[1], SECRETS[2], SECRETS[3], "tr\\\\"]
    payload = b"\x00\xff\r\nbin\x1a"
    status, stdout, stderr = _run(args, stdin=payload, env={"CCAI_P3": "v'1 \u2018"}, cwd=workdir)
    lines = stdout.decode("ascii").splitlines()
    testbase.assert_equal(status, 3, stderr)
    testbase.assert_equal(lines[0], ascii(expected_argv), stderr)
    testbase.assert_equal(lines[1], ascii(payload), stderr)
    reported_cwd = ast.literal_eval(lines[2])
    testbase.assert_equal(os.path.normcase(os.path.realpath(reported_cwd)), os.path.normcase(workdir))
    testbase.assert_equal(lines[3], ascii("v'1 \u2018"))
    return


def test_powershell_does_not_re_encode_the_program_output():
    program = "import sys; sys.stdout.buffer.write(b'\\xff\\x00\\xc3\\xa9\\r\\n'); sys.stderr.buffer.write(b'e\\xff')"
    status, stdout, stderr = _run([sys.executable, "-c", program])
    testbase.assert_equal(status, 0, stderr)
    testbase.assert_equal(stdout, b"\xff\x00\xc3\xa9\r\n")
    return


def test_powershell_delivers_a_large_payload_and_text_stdin():
    program = "import sys, hashlib; d = sys.stdin.buffer.read(); print(len(d), hashlib.sha256(d).hexdigest())"
    payload = bytes(range(256)) * 4096
    status, stdout, stderr = _run([sys.executable, "-c", program], stdin=payload)
    testbase.assert_equal(status, 0, stderr)
    testbase.assert_equal(stdout.decode("ascii").split(), [str(len(payload)), hashlib.sha256(payload).hexdigest()])

    status, stdout, stderr = _run([sys.executable, "-c", program], stdin="l\u00efne\n")
    testbase.assert_equal(stdout.decode("ascii").split()[0], str(len("l\u00efne\n".encode("utf-8"))))
    return


def test_powershell_without_stdin_gives_the_program_end_of_file():
    program = "import sys; print(repr(sys.stdin.buffer.read()))"
    status, stdout, stderr = _run([sys.executable, "-c", program])
    testbase.assert_equal(status, 0, stderr)
    testbase.assert_equal(stdout.decode("ascii").strip(), "b''")
    return


def test_powershell_reports_a_missing_program_as_a_failure():
    status, stdout, stderr = _run(["ccai-no-such-program-p3", "x"])
    testbase.assert_true(status != 0)
    testbase.assert_true(len(stderr.strip()) > 0)
    return


def test_powershell_elevation_check_on_windows():
    """
        On Windows the script refuses ``elevated=True`` exactly when the
        account is not an Administrator (GitHub's runners are), and runs the
        program otherwise.
    """
    if os.name != "nt":
        raise SkipError("The Administrator token check is Windows only.")
    is_admin = bool(ctypes.windll.shell32.IsUserAnAdmin())
    status, stdout, stderr = _run([sys.executable, "-c", "print('ran')"], elevated=True)
    if is_admin:
        testbase.assert_equal(status, 0, stderr)
        testbase.assert_equal(stdout.decode("ascii").strip(), "ran")
    else:
        testbase.assert_true(is_elevation_refusal(status, stderr), stderr)
        testbase.assert_equal(stdout, b"")
    return


def test_powershell_stdin_has_no_preamble_under_a_utf8_console():
    """
        With the console code page at 65001 (UTF-8), .NET would start the
        program's stdin with a UTF-8 BOM; the program must get the payload
        bytes only (and nothing at all without a payload).
    """
    if os.name != "nt":
        raise SkipError("The console code page is Windows only.")
    program = "import sys; print(ascii(sys.stdin.buffer.read()))"
    status, stdout, stderr = _run([sys.executable, "-c", program], stdin=b"\x00ab",
                                  console_prefix="chcp 65001 >NUL && ")
    testbase.assert_equal(status, 0, stderr)
    testbase.assert_equal(stdout.decode("ascii").strip(), ascii(b"\x00ab"))
    status, stdout, stderr = _run([sys.executable, "-c", program], console_prefix="chcp 65001 >NUL && ")
    testbase.assert_equal(stdout.decode("ascii").strip(), ascii(b""), stderr)
    return
