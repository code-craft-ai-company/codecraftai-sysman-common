"""
    The remote command line of the sysman SSH runners for POSIX targets
    (Red Hat, Ubuntu, macOS), W12 P3.

    An SSH server runs an exec request as ``<login shell> -c <command>``,
    so the runner turns an argv list into one shell command line, and
    keeps two kinds of data off that line, because SshAgent logs the line
    and the target's process list and shell auditing show it:

    - the stdin payload, written to the exec channel; ``bytes`` stdin is
      sent as base64 text and decoded on the target
      (``base64 -d | <command>``);
    - :class:`SecretArg` argv elements: each is sent on the channel as one
      base64 line ahead of the payload; a prelude of shell builtins
      (``read``, ``printf``, assignments) reads it into a shell variable,
      and the command line holds only the quoted variable reference.

    :func:`posix_command_line` builds the line and
    :func:`posix_channel_stdin` the channel text that goes with it.
"""

import base64
import re
import shlex

from typing import Mapping, Optional, Sequence, Union

from ccai.errors.exceptions import SemanticError
from ccai.interfaces.icommandrunner import SecretArg


#: Prefix of the remote shell variables that receive SecretArg values.
SECRET_VARIABLE_PREFIX = "__ccai_secret_"

#: The base64 decoder of GNU coreutils (Red Hat, Ubuntu) and BusyBox.
GNU_BASE64_DECODE = "base64 -d"

#: A base64 decoder spelling that both GNU coreutils and macOS accept
#: (macOS 12 and older know only ``-D`` / ``--decode``).
PORTABLE_BASE64_DECODE = "base64 --decode"

# A name ``export`` accepts: it goes on the command line unquoted, so
# anything else could end the assignment and start another command.
_ENVIRONMENT_NAME_PATTERN = re.compile(r"\A[A-Za-z_][A-Za-z0-9_]*\Z")


def check_environment_names(env: Optional[Mapping[str, str]]) -> None:
    """
        :param env: The variables for the command, or None.

        :raises SemanticError: When a name is not a shell variable name
                               (letters, digits and ``_``, not starting
                               with a digit).  The value is not shown.
    """
    if env is not None:
        for key in env.keys():
            if not isinstance(key, str) or _ENVIRONMENT_NAME_PATTERN.match(key) is None:
                err_msg_lines = [
                    "An environment variable name for an SSH runner must be a shell variable name.",
                    "    NAME: {!r}".format(key),
                ]
                raise SemanticError("\n".join(err_msg_lines))
    return


def posix_channel_stdin(
    *,
    secret_values: Sequence[str],
    stdin: Union[str, bytes, bytearray, None],
) -> Optional[str]:
    """
        Builds the text written to the exec channel: one base64 line per
        :class:`SecretArg` (read by the preludes of the command line), then
        the caller's payload (text as given, ``bytes`` as base64 text).

        :param secret_values: The SecretArg elements of the argv, in order.
        :param stdin: The caller's stdin payload, or None.

        :returns: The channel text, or None when there is nothing to send.
    """
    pieces = []
    for secret in secret_values:
        encoded = base64.b64encode(str(secret).encode("utf-8")).decode("ascii")
        pieces.append(encoded + "\n")

    if isinstance(stdin, (bytes, bytearray)):
        pieces.append(base64.b64encode(bytes(stdin)).decode("ascii"))
    elif stdin is not None:
        pieces.append(stdin)
    elif len(pieces) == 0:
        return None

    rtnval = "".join(pieces)
    return rtnval


def posix_secret_prelude(*, variable: str, base64_decode: str = GNU_BASE64_DECODE) -> str:
    """
        The shell clause that reads one base64 line from stdin into
        ``variable`` and decodes it there.  ``read``, ``printf`` and the
        assignments are shell builtins, so the value never appears in a
        command line; the trailing ``x`` keeps trailing newlines of the
        value that command substitution would otherwise strip.

        :param variable: The shell variable name.
        :param base64_decode: The target's base64 decoder command.
    """
    rtnval = (
        "IFS= read -r {var} && "
        "{var}=\"$(printf '%s' \"${var}\" | {decode} && printf x)\" && "
        "{var}=\"${{{var}%x}}\""
    ).format(var=variable, decode=base64_decode)
    return rtnval


def posix_command_line(
    *,
    args: Sequence[str],
    env: Optional[Mapping[str, str]],
    cwd: Optional[str],
    elevated: bool,
    sudo_path: str,
    decode_base64_stdin: bool = False,
    base64_decode: str = GNU_BASE64_DECODE,
    sudo_preserve_env: bool = False,
    stdin_from_devnull: bool = False,
) -> str:
    """
        Builds the shell command line for ``SshAgent.run_cmd``: the SecretArg
        preludes, ``export`` of each ``env`` entry, ``cd`` to ``cwd``, then the
        quoted argv (behind ``<sudo_path> -n`` when ``elevated``), joined with
        ``&&`` so a failing step stops the line.

        :param args: The argv; :class:`SecretArg` elements become quoted
                     references to the variables their preludes fill.
        :param env: Variables exported for the command, or None.
        :param cwd: The working directory, or None.
        :param elevated: Whether the command runs through ``sudo -n``.
        :param sudo_path: The sudo executable on the target.
        :param decode_base64_stdin: True for ``bytes`` stdin: the command
                                    reads it through ``<base64_decode> |``.
        :param base64_decode: The target's base64 decoder command.
        :param sudo_preserve_env: When True, an elevated command with ``env``
                                  runs through ``sudo -n
                                  --preserve-env=<names>`` so sudo keeps the
                                  exported variables (the intent of the
                                  Ubuntu and macOS local runners' ``-E``).
                                  sudo-rs, Ubuntu's sudo since 25.10, ignores
                                  ``-E`` but honours ``--preserve-env``;
                                  classic sudo needs a policy that allows it
                                  (``SETENV``, implied by ``ALL``).
        :param stdin_from_devnull: When True, the command reads ``/dev/null``:
                                   it gets end-of-file at once instead of
                                   waiting on a channel that SshAgent leaves
                                   open when there is no stdin to send.

        :returns: The command line.  It holds no stdin payload and no
                  SecretArg value.

        :raises SemanticError: When an ``env`` name is not a shell variable
                               name (see :func:`check_environment_names`).
    """
    check_environment_names(env)

    parts = []

    secret_count = 0
    for arg in args:
        if isinstance(arg, SecretArg):
            variable = "{}{}".format(SECRET_VARIABLE_PREFIX, secret_count)
            parts.append(posix_secret_prelude(variable=variable, base64_decode=base64_decode))
            secret_count += 1

    if env is not None:
        for key, value in env.items():
            parts.append("export {}={}".format(key, shlex.quote(value)))

    if cwd is not None:
        parts.append("cd {}".format(shlex.quote(cwd)))

    command_args = list(args)
    if elevated:
        sudo_prefix = [sudo_path, "-n"]
        if sudo_preserve_env and env is not None and len(env) > 0:
            sudo_prefix.append("--preserve-env={}".format(",".join(env.keys())))
        command_args = sudo_prefix + command_args

    quoted_args = []
    secret_index = 0
    for arg in command_args:
        if isinstance(arg, SecretArg):
            quoted_args.append('"${}{}"'.format(SECRET_VARIABLE_PREFIX, secret_index))
            secret_index += 1
        else:
            quoted_args.append(shlex.quote(arg))
    quoted_cmd = " ".join(quoted_args)

    if decode_base64_stdin:
        quoted_cmd = base64_decode + " | " + quoted_cmd
    elif stdin_from_devnull:
        quoted_cmd = quoted_cmd + " < /dev/null"

    parts.append(quoted_cmd)

    rtnval = " && ".join(parts)
    return rtnval


__all__ = [
    "GNU_BASE64_DECODE",
    "PORTABLE_BASE64_DECODE",
    "SECRET_VARIABLE_PREFIX",
    "check_environment_names",
    "posix_channel_stdin",
    "posix_command_line",
    "posix_secret_prelude",
]
