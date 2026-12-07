"""
    The remote command of the sysman SSH runner for Windows targets
    (W12 P3).

    Windows OpenSSH runs an exec request through the account's default
    shell, ``cmd.exe /c`` unless the ``DefaultShell`` registry value names
    another.  The Windows runner gives an argv list the meaning
    :func:`subprocess.run` gives it locally: the program is started
    directly (no shell), with the arguments quoted by the Microsoft C
    runtime rules (:func:`subprocess.list2cmdline`).  It does so through
    PowerShell, whatever the default shell is:

    1. The exec command is fixed and short:
       ``powershell.exe -NoLogo -NoProfile -NonInteractive -EncodedCommand
       <bootstrap>`` (:func:`powershell_command_line`).  The bootstrap reads
       one base64 line from stdin and runs it as the runner script.  Only
       base64 characters follow the executable, so ``cmd.exe``, PowerShell
       and POSIX shells all pass the line unchanged, and the cmd.exe line
       limit (8191 characters) never applies, however long the argv.
    2. The channel text (:func:`powershell_channel_stdin`) carries the
       runner script (:func:`powershell_runner_script`), one base64 line
       per :class:`SecretArg`, then the stdin payload as base64.  Neither
       the argv, nor a secret, nor the payload is on the command line
       SshAgent logs.
    3. The script starts the program with
       :class:`System.Diagnostics.ProcessStartInfo`, ``env`` merged into the
       target's environment, ``cwd`` as working directory, writes the
       payload bytes to its stdin and closes it (the program sees
       end-of-file), and exits with the program's exit code.  The program
       writes straight to the channel's stdout and stderr: PowerShell does
       not re-encode its output.

    ``elevated=True`` cannot raise privileges over SSH: the token is the
    one the server logged the account on with.  The script checks that it
    is an Administrator token and otherwise exits with
    :data:`ELEVATION_REQUIRED_STATUS` (740, ERROR_ELEVATION_REQUIRED) and
    :data:`ELEVATION_REQUIRED_MARKER` on stderr, without starting the
    program, as the local runner refuses an elevated call from a process
    that is not elevated.

    Works with Windows PowerShell 5.1 (``powershell.exe``) and PowerShell 7
    (``pwsh``).
"""

import base64

from typing import Mapping, Optional, Sequence, Union

from ccai.errors.exceptions import SemanticError
from ccai.interfaces.icommandrunner import SecretArg

from ccai.sysman.common.pythonenvironmentlayout import escape_powershell_single_quoted


#: The default PowerShell executable on the target.
DEFAULT_POWERSHELL_PATH = "powershell.exe"

#: The exit status of a refused ``elevated=True`` call (Windows
#: ERROR_ELEVATION_REQUIRED).
ELEVATION_REQUIRED_STATUS = 740

#: The stderr line the script writes when it refuses an ``elevated=True``
#: call; the runner reports the refusal when both the status and this
#: line are present.
ELEVATION_REQUIRED_MARKER = (
    "ccai-sysman: elevated=True needs an Administrator token on the target; "
    "the command was not started."
)

# Run by the bootstrap: reads the runner script (one base64 line of UTF-8)
# from stdin and runs it in the top-level scope, so its 'exit' ends
# PowerShell with the program's exit code.
_BOOTSTRAP_SCRIPT = (
    "$ccaiScript = [Console]::In.ReadLine(); "
    ". ([ScriptBlock]::Create([Text.Encoding]::UTF8.GetString("
    "[Convert]::FromBase64String($ccaiScript))))"
)

# The runner script.  {secret_count}, {elevation_check}, {argv_items},
# {environment}, {working_directory} and {read_payload} are filled in by
# powershell_runner_script; every other brace is doubled.
_RUNNER_SCRIPT_TEMPLATE = """\
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$ccaiReader = [Console]::In

function ConvertFrom-CcaiBase64Text([string] $Text) {{
    return [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($Text))
}}

# One argument as the Microsoft C runtime parses it (subprocess.list2cmdline).
function ConvertTo-CcaiArgument([string] $Argument) {{
    if ($Argument.Length -gt 0 -and $Argument -notmatch '[\\s"]') {{
        return $Argument
    }}
    $quoted = '"'
    $backslashes = 0
    foreach ($character in $Argument.ToCharArray()) {{
        if ($character -eq '\\') {{
            $backslashes++
        }} elseif ($character -eq '"') {{
            $quoted += ('\\' * (2 * $backslashes + 1)) + '"'
            $backslashes = 0
        }} else {{
            $quoted += ('\\' * $backslashes) + $character
            $backslashes = 0
        }}
    }}
    $quoted += ('\\' * (2 * $backslashes)) + '"'
    return $quoted
}}

$ccaiSecrets = @()
for ($index = 0; $index -lt {secret_count}; $index++) {{
    $ccaiSecrets += ,(ConvertFrom-CcaiBase64Text $ccaiReader.ReadLine())
}}
{elevation_check}
$ccaiArgv = @({argv_items})
$ccaiStartInfo = New-Object System.Diagnostics.ProcessStartInfo
$ccaiStartInfo.FileName = $ccaiArgv[0]
$ccaiArguments = @($ccaiArgv | Select-Object -Skip 1 | ForEach-Object {{ ConvertTo-CcaiArgument $_ }})
$ccaiStartInfo.Arguments = $ccaiArguments -join ' '
$ccaiStartInfo.UseShellExecute = $false
$ccaiStartInfo.RedirectStandardInput = $true
{environment}
{working_directory}
$ccaiPayload = [byte[]] @()
{read_payload}
# The program's stdin must get the payload bytes and nothing else.  .NET builds
# the stdin writer with an encoding whose preamble (a UTF-8 BOM when the console
# code page is 65001) it writes as the process starts, so an encoding without
# one is used: StandardInputEncoding (.NET Core, PowerShell 7) or, on .NET
# Framework (Windows PowerShell 5.1), Console.InputEncoding.
$ccaiNoPreamble = New-Object System.Text.UTF8Encoding($false)
if ($null -ne $ccaiStartInfo.GetType().GetProperty('StandardInputEncoding')) {{
    $ccaiStartInfo.StandardInputEncoding = $ccaiNoPreamble
}} elseif ([Console]::InputEncoding.GetPreamble().Length -gt 0) {{
    try {{
        [Console]::InputEncoding = $ccaiNoPreamble
    }} catch {{
        # No console to set the code page of: set the cached encoding instead.
        $ccaiField = [Console].GetField('inputEncoding', [Reflection.BindingFlags] 'NonPublic, Static')
        if ($null -ne $ccaiField) {{
            $ccaiField.SetValue($null, $ccaiNoPreamble)
        }}
    }}
}}
$ccaiProcess = [System.Diagnostics.Process]::Start($ccaiStartInfo)
try {{
    $ccaiInput = $ccaiProcess.StandardInput.BaseStream
    $ccaiInput.Write($ccaiPayload, 0, $ccaiPayload.Length)
    $ccaiInput.Flush()
}} catch [System.IO.IOException] {{
    # The program exited without reading all of its input.
}}
try {{
    $ccaiProcess.StandardInput.Close()
}} catch [System.IO.IOException] {{
}}
$ccaiProcess.WaitForExit()
exit $ccaiProcess.ExitCode
"""

_ELEVATION_CHECK_TEMPLATE = """\
$ccaiIdentity = [Security.Principal.WindowsIdentity]::GetCurrent()
$ccaiPrincipal = New-Object Security.Principal.WindowsPrincipal($ccaiIdentity)
if (-not $ccaiPrincipal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {{
    [Console]::Error.WriteLine('{marker}')
    exit {status}
}}"""

_READ_PAYLOAD = "$ccaiPayload = [Convert]::FromBase64String($ccaiReader.ReadToEnd())"


def _quoted(value: str) -> str:
    """
        :returns: ``value`` as a PowerShell single-quoted literal.
    """
    rtnval = "'{}'".format(escape_powershell_single_quoted(value=str(value)))
    return rtnval


def _encode_command(script: str) -> str:
    """
        :returns: ``script`` in the form ``-EncodedCommand`` takes (base64 of
                  UTF-16LE).
    """
    rtnval = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    return rtnval


def check_windows_environment_names(env: Optional[Mapping[str, str]]) -> None:
    """
        :param env: The variables for the command, or None.

        :raises SemanticError: When a name is empty or holds ``=`` or NUL,
                               which a Windows environment block cannot
                               hold.  The value is not shown.
    """
    if env is not None:
        for key in env.keys():
            if not isinstance(key, str) or len(key) == 0 or "=" in key or "\0" in key:
                err_msg_lines = [
                    "An environment variable name for the Windows SSH runner must be non-empty "
                    "and hold neither '=' nor NUL.",
                    "    NAME: {!r}".format(key),
                ]
                raise SemanticError("\n".join(err_msg_lines))
    return


def powershell_command_line(*, powershell_path: str = DEFAULT_POWERSHELL_PATH) -> str:
    """
        Builds the exec command: PowerShell with the fixed bootstrap that
        reads the runner script from stdin.

        :param powershell_path: The PowerShell executable on the target
                                (``powershell.exe``, ``pwsh`` or a full
                                path; quoted when it holds a space).

        :returns: The command line; it holds nothing of the argv.
    """
    executable = powershell_path
    if " " in executable or "\t" in executable:
        executable = '"{}"'.format(executable)
    rtnval = "{} -NoLogo -NoProfile -NonInteractive -EncodedCommand {}".format(
        executable, _encode_command(_BOOTSTRAP_SCRIPT),
    )
    return rtnval


def powershell_runner_script(
    *,
    args: Sequence[str],
    env: Optional[Mapping[str, str]],
    cwd: Optional[str],
    elevated: bool,
    check_elevation: bool = True,
    has_stdin: bool = False,
) -> str:
    """
        Builds the runner script for one command.

        :param args: The argv; ``args[0]`` is the program, found as
                     CreateProcess finds it (``.exe`` may be left out).
                     :class:`SecretArg` elements are read from the channel,
                     their values are not in the script.
        :param env: Variables merged into the target's environment, or None.
        :param cwd: The working directory, or None.
        :param elevated: Whether the caller requires an Administrator token.
        :param check_elevation: When False, ``elevated`` is not checked (for
                                targets that manage elevation another way,
                                such as JEA endpoints).
        :param has_stdin: Whether a payload follows the secret lines.

        :returns: The script text.

        :raises SemanticError: When ``args`` is empty or an ``env`` name is
                               not usable (see
                               :func:`check_windows_environment_names`).
    """
    if len(args) == 0:
        raise SemanticError("The Windows SSH runner needs a program to run: 'args' is empty.")
    check_windows_environment_names(env)

    argv_items = []
    secret_index = 0
    for arg in args:
        if isinstance(arg, SecretArg):
            argv_items.append("$ccaiSecrets[{}]".format(secret_index))
            secret_index += 1
        else:
            argv_items.append(_quoted(arg))

    elevation_check = ""
    if elevated and check_elevation:
        elevation_check = _ELEVATION_CHECK_TEMPLATE.format(
            marker=escape_powershell_single_quoted(value=ELEVATION_REQUIRED_MARKER),
            status=ELEVATION_REQUIRED_STATUS,
        )

    environment_lines = []
    if env is not None:
        for key, value in env.items():
            environment_lines.append(
                "$ccaiStartInfo.EnvironmentVariables[{}] = {}".format(_quoted(key), _quoted(value))
            )

    working_directory = ""
    if cwd is not None:
        working_directory = "$ccaiStartInfo.WorkingDirectory = {}".format(_quoted(cwd))

    read_payload = _READ_PAYLOAD if has_stdin else ""

    rtnval = _RUNNER_SCRIPT_TEMPLATE.format(
        secret_count=secret_index,
        elevation_check=elevation_check,
        argv_items=", ".join(argv_items),
        environment="\n".join(environment_lines),
        working_directory=working_directory,
        read_payload=read_payload,
    )
    return rtnval


def powershell_channel_stdin(
    *,
    script: str,
    secret_values: Sequence[str],
    stdin: Union[str, bytes, bytearray, None],
    stdin_encoding: str = "utf-8",
) -> str:
    """
        Builds the text written to the exec channel: the runner script as one
        base64 line, one base64 line per :class:`SecretArg`, then the payload
        as base64 (text encoded with ``stdin_encoding`` first).  Everything
        is ASCII, so the target's console code page does not matter.

        :param script: The runner script (:func:`powershell_runner_script`,
                       built with ``has_stdin`` True exactly when ``stdin``
                       is not None).
        :param secret_values: The SecretArg elements of the argv, in order.
        :param stdin: The payload, or None.
        :param stdin_encoding: The encoding of a text payload.

        :returns: The channel text.
    """
    pieces = [base64.b64encode(script.encode("utf-8")).decode("ascii") + "\n"]
    for secret in secret_values:
        pieces.append(base64.b64encode(str(secret).encode("utf-8")).decode("ascii") + "\n")

    if isinstance(stdin, (bytes, bytearray)):
        pieces.append(base64.b64encode(bytes(stdin)).decode("ascii"))
    elif stdin is not None:
        pieces.append(base64.b64encode(stdin.encode(stdin_encoding)).decode("ascii"))

    rtnval = "".join(pieces)
    return rtnval


def is_elevation_refusal(status: Optional[int], stderr: Optional[str]) -> bool:
    """
        :returns: True when a result is the script's refusal of an
                  ``elevated=True`` call (status 740 and the marker line).
    """
    rtnval = (
        status == ELEVATION_REQUIRED_STATUS
        and stderr is not None
        and ELEVATION_REQUIRED_MARKER in stderr
    )
    return rtnval


__all__ = [
    "DEFAULT_POWERSHELL_PATH",
    "ELEVATION_REQUIRED_MARKER",
    "ELEVATION_REQUIRED_STATUS",
    "check_windows_environment_names",
    "is_elevation_refusal",
    "powershell_channel_stdin",
    "powershell_command_line",
    "powershell_runner_script",
]
