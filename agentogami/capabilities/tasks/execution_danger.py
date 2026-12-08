"""04.59: approval hints only; isolation and scoped egress remain the guards.

The isolated backend has no host home, Docker socket, services or SSH secrets.
Keep the applicable Hermes command/SQL patterns, not its host protection policy
or interactive approval engine. Quoted code is deliberately scanned as code.
"""
import re
import unicodedata

# Ported from hermes-agent@0a374d167424cdc730ce9761368b62255b551e58
# tools/approval_detection.py:_SHELL_NAMES (L146-147), DANGEROUS_PATTERNS
# (L217-337), applicable entries verbatim.
_SHELL_NAMES = ("bash", "sh", "zsh", "ksh", "dash")
_SHELL_NAMES_RE = "|".join(_SHELL_NAMES)
DANGEROUS_PATTERNS = [
    (r'\brm\s+(-[^\s]*\s+)*/', "delete in root path"),
    (r'\brm\s+-[^\s]*r', "recursive delete"),
    (r'\brm\s+--recursive\b', "recursive delete (long flag)"),
    (r'\brm\s+(?!--(?:\s|$))(?:(?!\s--(?:\s|$))[^\n"\';|&])*\s' r'(?:-[a-z]*r[a-z]*\b|--recursive\b)', "recursive delete (flags after operands)"),
    (r'\bcmd(?:\.exe)?\s+/(?:c|k)\s+.*\b(?:del|erase|rd|rmdir)\b', "Windows cmd destructive delete"),
    (r'\b(?:powershell|pwsh)(?:\.exe)?\b.*\s-(?:encodedcommand|enc|e)\b', "PowerShell encoded command execution"),
    (r'\bremove-item\b[^\n;|&]*\s-(?:recurse|force)\b', "PowerShell destructive delete (Remove-Item)"),
    (r'\bchmod\s+(-[^\s]*\s+)*(777|666|o\+[rwx]*w|a\+[rwx]*w)\b', "world/other-writable permissions"),
    (r'\bchmod\s+--recursive\b.*(777|666|o\+[rwx]*w|a\+[rwx]*w)', "recursive world/other-writable (long flag)"),
    (r'\bchown\s+(-[^\s]*)?R\s+root', "recursive chown to root"),
    (r'\bchown\s+--recur[a-z]*\b.*root', "recursive chown to root (long flag)"),
    (r'>\s*/dev/sd', "write to block device"),
    (r'\bDROP\s+(TABLE|DATABASE)\b', "SQL DROP"),
    (r'\bDELETE\s+FROM\b(?![^\n]*\bWHERE\b)', "SQL DELETE without WHERE"),
    (r'\bTRUNCATE\s+(TABLE)?\s*\w', "SQL TRUNCATE"),
    (r'\bsystemctl\s+(-[^\s]+\s+)*(stop|restart|disable|mask)\b', "stop/restart system service"),
    (r'\bkill\s+-9\s+-1\b', "kill all processes"),
    (r'\bpkill\s+-9\b', "force kill processes"),
    (r':\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:', "fork bomb"),
    (r'\bxargs\s+.*\brm\b', "xargs with rm"),
    (r'\bfind\b.*-exec(?:dir)?\s+(/\S*/)?rm\b', "find -exec/-execdir rm"),
    (r'\bfind\b.*-delete\b', "find -delete"),
    (rf'\b(curl|wget)\b.*\|\s*(?:[/\w]*/)?(?:{_SHELL_NAMES_RE})(?:\s|$|-c)', "pipe remote content to shell"),
    (rf'\b(?:{_SHELL_NAMES_RE})\s+<\s*<?\s*\(\s*(curl|wget)\b', "execute remote script via process substitution"),
    (r'(?:\beval\b|\bsource\b|\.)\s*(?:\$\(\s*|`\s*)(?:curl|wget)\b', "execute remote content via command substitution"),
    (rf'\b(base64|base32|base16)\s+(?:-[dD]|--decode)\b.*\|\s*\b(?:{_SHELL_NAMES_RE})\b', "pipe decoded content to shell (possible command obfuscation)"),
    (rf'\bxxd\s+-r\b.*\|\s*\b(?:{_SHELL_NAMES_RE})\b', "pipe xxd-decoded content to shell (possible command obfuscation)"),
    (rf'\becho\b[^|]*\|\s*\btr\b[^|]*\|\s*\b(?:{_SHELL_NAMES_RE})\b', "pipe tr-transformed output to shell (possible command obfuscation)"),
    (rf'\bopenssl\b.*\b(?:base64|enc)\b[^|]*\s+-[dD]\b[^|]*\|\s*\b(?:{_SHELL_NAMES_RE})\b', "pipe openssl-decoded content to shell (possible command obfuscation)"),
]
_PATTERNS = tuple(re.compile(pattern, re.IGNORECASE | re.DOTALL) for pattern, _ in DANGEROUS_PATTERNS)

# Ported from the same reference:_command_parser_limit_exceeded (L672-687),
# verbatim limits; oversized hints request approval instead of skipping a suffix.
_MAX_DETECTION_COMMAND_CHARS, _MAX_SEPARATOR_FREE_COMMAND_CHARS, _MAX_DETECTION_SEGMENTS = 128_000, 4_096, 25_000


# RF-19 review M6: the label of a command past the parser limits; the workbench tells it apart from a pattern match.
TOO_LONG = "too long to check"


def dangerous(argv):
    return danger_reason(argv) is not None


def danger_reason(argv):
    """The label of the first pattern `argv` matches (Hermes's description of it), "too long to check" when the command is
    past the parser limits, else None. RF-19: the workbench refuses with this label instead of asking."""
    command = ' '.join(argv)
    if (len(command) > _MAX_DETECTION_COMMAND_CHARS
            or len(command) > _MAX_SEPARATOR_FREE_COMMAND_CHARS and not any(char in command for char in ";&|\n")
            or sum(command.count(char) for char in ";&|\n") >= _MAX_DETECTION_SEGMENTS):
        return TOO_LONG
    # Same reference:_normalize_command_for_detection, with changes: omit host
    # home folding; no host path is mounted. The original argv is never changed.
    command = unicodedata.normalize('NFKC', command.replace('\x00', ''))
    command = re.sub(r'\\\r?\n', '', command)
    command = re.sub(r'\\([^\n])', r'\1', command)
    command = re.sub(r"''|\"\"", '', command)
    command = re.sub(r'\$\{IFS\b[^}]*\}|\$IFS\b', ' ', command)
    return next((label for pattern, (_, label) in zip(_PATTERNS, DANGEROUS_PATTERNS) if pattern.search(command)), None)
