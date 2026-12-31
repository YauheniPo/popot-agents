"""Bounded observations of actual tool results, distinct from task acceptance."""
import hashlib
import json
import os
import re
import shlex
from datetime import datetime, timezone

from popot_agents.pr_checks import SONAR_CRITERIA, ci_result
from popot_agents.progress import redact_text

MAX_RECEIPTS = 16


_SHELL_OUTPUT_TRAILER = re.compile(
    r'\nFull output: (\.tool-results/[a-f0-9]{32}\.txt)\nRead with read_tool_output path=\1 offset=0 limit=\d+\.\Z')


def file_read_command(arguments):
    """Recognize only a single literal file reader, without shell expansion or redirection."""
    command = arguments.get('command') if isinstance(arguments, dict) else None
    if isinstance(command, str) and re.fullmatch(r'[ \t]*(cat|head|tail|wc)(?:[ \t]+[A-Za-z0-9._/+-]+)+[ \t]*', command):
        return command.split()[0]
    return None


def comparable_tool_output(name, content):
    """Ignore the per-call archive path only when the complete shell output is visible."""
    if name == 'bash' and isinstance(content, str) and content.startswith('exit_code='):
        return _SHELL_OUTPUT_TRAILER.sub('', content)
    return content


def tool_progress_receipt(content, operation=None):
    """Fingerprint the observed tool result before the harness archives it."""
    content = comparable_tool_output((operation or {}).get('name'), content)
    try:
        value = json.loads(content)
    except (ValueError, TypeError):
        value = {}
    if isinstance(value, dict) and any(value.get(key) for key in ('outcome_unknown', 'pending')):
        return None
    failed = (isinstance(value, dict) and any(value.get(key) for key in ('isError', 'error'))
              or isinstance(content, str) and content.startswith('exit_code=')
              and not content.startswith('exit_code=0\n'))
    if failed:
        # A new failure can advance diagnosis; retrying the same failure cannot.
        return 'failure', hashlib.sha256(str(content).encode()).hexdigest()
    if (operation and operation.get('name') == 'bash' and isinstance(content, str)
            and content.startswith('exit_code=0\n') and '[output truncated]' not in content):
        try:
            arguments = json.loads(operation.get('arguments', ''))
        except (ValueError, TypeError):
            arguments = None
        if file_read_command(arguments):
            return 'inspection', hashlib.sha256(content.encode()).hexdigest()
    digest = hashlib.sha256(json.dumps([operation, content], sort_keys=True).encode()).hexdigest()
    return 'receipt', digest


def _progress_value(receipt):
    kind = receipt.get('kind')
    revision = receipt.get('revision')
    if kind == 'revision' and revision:
        return ['revision', revision]
    if kind not in {'checks', 'ci', 'publication', 'commit', 'pr_readiness', 'sonar_issues'}:
        return None
    summary = receipt.get('summary', '')
    if kind == 'checks':
        # Pytest adds a second clock representation for long runs.
        summary = re.sub(r'\b\d+(?:\.\d+)?\s*(?:seconds?|s)\b(?: \(\d+:\d{2}:\d{2}\))?',
                         '<duration>', summary)
    value = [kind, revision, receipt.get('repository'), receipt.get('pullRequest'),
             receipt.get('status'), summary, receipt.get('exitCode')]
    if kind == 'checks':
        if receipt.get('checkScope'):
            value.append(receipt['checkScope'])
        elif not _check_summary(summary):
            value.append(receipt.get('commandSha256'))
    if kind in {'commit', 'publication'}:
        value.append(receipt.get('outputSha256'))
    return value


def pr_progress_keys(receipts):
    """Stable observations across turns, child sessions and repeated PR polling."""
    keys = set()
    for receipt in receipts:
        if receipt.get('source') != 'tool_result' or receipt.get('outcomeUnknown'):
            continue
        value = _progress_value(receipt)
        if value is None:
            continue
        keys.add(hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest())
    return keys


def child_resolution(previous, child, revision=None, *, require_evidence=True):
    """Record acceptance of this failed subtask, never another child's success."""
    outcome = child.get('outcome') or {}
    evidence = outcome.get('evidence', [])
    if (child.get('role') != previous.get('role') or outcome and (outcome.get('status') != 'completed'
            or outcome.get('errors') or outcome.get('remaining_work'))):
        raise RuntimeError('Recovered child still has unresolved work')
    if require_evidence and (not isinstance(evidence, list) or not any(isinstance(item, str) and item.strip() for item in evidence)):
        raise RuntimeError('Recovered child must provide evidence before resolving its prior failure')
    if revision and outcome.get('revision') != revision.lower():
        raise RuntimeError('Recovered child verified a different revision; prior failure remains open')
    return {'session_id': previous.get('session_id'), 'resolved_by': child['sessionId'],
            'role': child['role'], 'previous_reason': previous.get('outcome', {}).get('reason'),
            'revision': outcome.get('revision'), 'evidence': evidence,
            'resolved_at': datetime.now(timezone.utc).isoformat()}


_SHA = r'[a-fA-F0-9]{40}'
_NAME = r'[A-Za-z0-9_.-]+'
_PULL_REQUEST_URL = re.compile(r'github\.com/(?:repos/)?(' + _NAME + r')/(' + _NAME + r')/(?:pull|pulls)/(\d+)')
_SHELLS = {'bash', 'dash', 'sh', 'zsh'}
_WRAPPERS = {'command', 'env', 'exec', 'nice', 'nohup', 'sudo', 'time', 'timeout'}
# Options a wrapper accepts before its own command: flags that take no operand,
# options that take one, and options that make the wrapper skip the command.
# Anything outside a grammar fails closed: the guard must not guess a command ran.
_WRAPPER_OPTIONS = {
    'command': ({'-p', '--'}, {}, {'-v', '-V'}),
    'env': ({'-i', '--ignore-environment', '-v', '--debug', '--'},
            {'-u': 1, '--unset': 1, '-C': 1, '--chdir': 1, '-S': 1, '--split-string': 1},
            {'-0', '--null'}),
    'exec': ({'-c', '-l', '--'}, {'-a': 1}, set()),
    'nohup': (set(), set(), {'--help', '--version'}),
    'sudo': ({'-A', '--askpass', '-B', '--bell', '-b', '--background', '-E', '--preserve-env',
              '-H', '--set-home', '-i', '--login', '-K', '--remove-timestamp', '-k',
              '--reset-timestamp', '-N', '--no-update', '-n', '--non-interactive', '-P',
              '--preserve-groups', '-S', '--stdin', '-s', '--shell', '--'},
             {'-a': 1, '--auth-type': 1, '-c': 1, '--login-class': 1, '-C': 1, '-D': 1,
              '--chdir': 1, '--close-from': 1, '--command-timeout': 1, '-g': 1,
              '--group': 1, '-h': 1, '--host': 1, '-p': 1, '--preserve-env': 1,
              '--prompt': 1, '-R': 1, '--chroot': 1, '-r': 1, '--role': 1, '-T': 1,
              '-t': 1, '--type': 1, '-U': 1, '--other-user': 1, '-u': 1, '--user': 1},
             {'-e', '--edit', '-l', '--list', '-v', '--validate', '-V', '--version'}),
    'time': ({'-p', '--portability'}, {}, set()),
}
# GNU `time` is also a binary with its own grammar when the command names a path.
_GNU_TIME_OPTIONS = ({'-a', '--append', '-v', '--verbose', '-q', '--quiet', '--'},
                     {'-f': 1, '--format': 1, '-o': 1, '--output': 1}, set())
_ASSIGNING_WRAPPERS = {'env', 'sudo'}
_OPERATORS = {'&&', '||', ';', '|', '&'}
_GIT_GLOBAL_OPTIONS = {'-C', '-c', '--git-dir', '--work-tree', '--namespace', '--exec-path', '--super-prefix'}
_DURATION = re.compile(r'\d+(?:\.\d+)?[smhd]?')
_INTEGER = re.compile(r'[+-]?\d+')
_GIT_GLOBAL_FLAGS = {'--no-pager', '-P', '--paginate', '--bare'}
_REV_PARSE_FLAGS = {'--verify', '-q', '--quiet', '--'}
_HEAD_WORDS = ('HEAD', 'HEAD^{commit}')
# Reserved words that can precede a simple command inside one shell segment.
_RESERVED = {'!', '{', '}', 'if', 'then', 'elif', 'else', 'fi', 'for', 'while',
             'until', 'do', 'done', 'case', 'esac', 'select', 'function'}
_ASSIGNMENT = re.compile(r'[A-Za-z_][A-Za-z0-9_]*=\S*')


_QUOTED = '\x01'
_QUOTE_END = '\x02'
_ESCAPED = {}
_ESCAPE_VALUES = {}


def _placeholder(char):
    """A word character standing in for an escaped character until tokenizing."""
    if char not in _ESCAPED:
        placeholder = chr(0xE000 + len(_ESCAPED))
        _ESCAPED[char] = placeholder
        _ESCAPE_VALUES[placeholder] = char
    return _ESCAPED[char]


class _Word(str):
    """A shell word that remembers which parts quoting or escaping produced."""

    quoted = False
    name_quoted = False


def _marked(command):
    """Command with markers inside quoted words and stand-ins for escaped characters."""
    pieces, quote, index = [], None, 0
    while index < len(command):
        char = command[index]
        if quote:
            if char == quote:
                pieces.append(_QUOTE_END + char)
                quote = None
            elif char == '\\' and quote == '"' and index + 1 < len(command):
                index += 1
                pieces.append('\\' + command[index])
            else:
                pieces.append(char)
        elif char in {'"', "'"}:
            quote = char
            pieces.append(char + _QUOTED)
        elif char == '\\' and index + 1 < len(command):
            index += 1
            escaped = command[index]
            # An escaped newline is a continuation the shell removes; every other
            # escaped character is a literal that cannot end the word or start one.
            pieces.append('\\\n' if escaped == '\n' else _placeholder(escaped))
        else:
            pieces.append(char)
        index += 1
    return ''.join(pieces)


def _tokenize(command):
    """Shell tokens with unquoted operators separated and quoted text kept intact."""
    lexer = shlex.shlex(_marked(command or ''), posix=True, punctuation_chars='();<>|&`')
    lexer.whitespace_split = True
    lexer.commenters = '#'
    try:
        raw = list(lexer)
    except ValueError:
        return []
    marks = [_QUOTED, _QUOTE_END, *_ESCAPE_VALUES]
    tokens = []
    for token in raw:
        text = token
        for placeholder, char in _ESCAPE_VALUES.items():
            text = text.replace(placeholder, char)
        word = _Word(text.replace(_QUOTED, '').replace(_QUOTE_END, ''))
        word.quoted = any(mark in token for mark in marks)
        equals = token.find('=')
        # `A='b'` is an assignment, while `'A'=b`, `A"=b"` and `A\=b` are commands.
        word.name_quoted = equals < 0 or any(mark in token[:equals] for mark in marks)
        tokens.append(word)
    return tokens


def _line_commands(line):
    commands, current, skip_target = [], [], False
    for token in _tokenize(line):
        if skip_target:
            skip_target = False
            continue
        if not token.quoted and (token in _OPERATORS
                                 or token and set(token) <= set('();|&`')):
            if current:
                commands.append(current)
            current = []
        elif not token.quoted and re.fullmatch(r'&?\d?[<>]+\|?&?\d?', token):
            if current and current[-1].isdigit():
                current.pop()
            skip_target = True
        elif not token.quoted and re.fullmatch(r'&?\d?[<>]+\|?&?\S+', token):
            continue
        else:
            current.append(token)
    if current:
        commands.append(current)
    return commands


def _lines(command):
    """Physical lines, except that a quoted or escaped newline stays in its line."""
    lines, current, quote, escaped = [], [], None, False
    for char in command or '':
        if escaped:
            if char == '\n':
                # The shell removes a backslash-newline continuation entirely.
                current.pop()
            else:
                current.append(char)
            escaped = False
        elif quote != "'" and char == '\\':
            current.append(char)
            escaped = True
        elif quote:
            current.append(char)
            if char == quote:
                quote = None
        elif char in {'"', "'"}:
            quote = char
            current.append(char)
        elif char == '\n':
            lines.append(''.join(current))
            current = []
        else:
            current.append(char)
    lines.append(''.join(current))
    return lines


_HEREDOC_WORD = re.compile(r'[A-Za-z0-9_.-]+')
_ARITHMETIC = (('$((', '))'), ('$[', ']'), ('((', '))'))


class _LineScan:
    """One physical line's heredoc, quote and arithmetic state machine."""

    def __init__(self, line, quote, closer, offsets):
        self.line, self.quote, self.closer, self.offsets = line, quote, closer, offsets
        self.index, self.word_start, self.substitutions = 0, True, 0
        self.found, self.finished = [], False

    def scan(self):
        while self.index < len(self.line) and not self.finished:
            self.step()
        return self.found, self.quote, self.closer

    def step(self):
        char = self.line[self.index]
        if self.closer:
            self._close_group()
        elif self.quote:
            self._skip_quoted(char)
        elif char == '\\':
            self.word_start, self.index = False, self.index + 2
        elif char == '#' and self.word_start:
            self.finished = True
        elif char in {'"', "'"}:
            self.quote, self.word_start, self.index = char, False, self.index + 1
        elif self.line.startswith('<<', self.index):
            self._heredoc()
        elif pair := self._arithmetic_pair():
            self._skip_arithmetic(pair)
        elif self.line.startswith('$(', self.index):
            self.substitutions += 1
            self.word_start = False
            self.index += 2
        elif char == ')':
            self._close_substitution()
        elif char in ' \t\n;&|(':
            self.word_start, self.index = True, self.index + 1
        else:
            self.word_start, self.index = False, self.index + 1

    def _close_group(self):
        end = self.line.rfind(self.closer, self.index)
        if end < 0:
            self.finished = True
            return
        self.index = end + len(self.closer)
        self.closer, self.word_start = None, False

    def _skip_quoted(self, char):
        if char == '\\' and self.quote == '"':
            self.index += 1
        elif char == self.quote:
            self.quote = None
        self.word_start = False
        self.index += 1

    def _arithmetic_pair(self):
        return next((pair for pair in _ARITHMETIC if self.line.startswith(pair[0], self.index)), None)

    def _skip_arithmetic(self, pair):
        opener, end_token = pair
        end = self.line.rfind(end_token, self.index + len(opener))
        if end < 0:
            self.closer, self.finished = end_token, True
            return
        self.index = end + len(end_token)
        self.word_start = False

    def _close_substitution(self):
        if self.substitutions:
            self.substitutions -= 1
        else:
            self.word_start = True
        self.index += 1

    def _heredoc(self):
        if self.line.startswith('<<<', self.index):
            self.word_start, self.index = False, self.index + 3
            return
        opener = self.index
        word, strip_tabs, escaped, closing, end = self._heredoc_delimiter()
        self.index = end
        if not word:
            self.finished = True
            return
        if self.index < len(self.line) and self.line[self.index] not in ' \t;&|<>()':
            # The delimiter word continues past what the scan can resolve
            # (for example `<<EOF#tag`): keep the body opaque instead of
            # closing it before the shell would.
            unknown = (None, strip_tabs, True)
            self.found.append(unknown + (opener,) if self.offsets else unknown)
            self.finished = True
            return
        item = (word, strip_tabs, escaped or bool(closing))
        self.found.append(item + (opener,) if self.offsets else item)
        self.word_start = False

    def _heredoc_delimiter(self):
        """Delimiter word and the index the scan resumes at."""
        start = self.index + 2
        strip_tabs = self.line.startswith('-', start)
        position = start + (1 if strip_tabs else 0)
        while position < len(self.line) and self.line[position] in ' \t':
            position += 1
        escaped = self.line[position:position + 1] == '\\'
        position += 1 if escaped else 0
        closing = self.line[position] if self.line[position:position + 1] in {'"', "'"} else None
        if closing:
            end = self.line.find(closing, position + 1)
            word = self.line[position + 1:end] if end != -1 else ''
            return word, strip_tabs, escaped, closing, (end + 1 if end != -1 else len(self.line))
        match = _HEREDOC_WORD.match(self.line, position)
        if not match:
            return '', strip_tabs, escaped, closing, len(self.line)
        return match[0], strip_tabs, escaped, closing, match.end()


def _scan_line(line, quote=None, closer=None, *, offsets=False):
    """Heredoc openers on one physical line plus the quote and arithmetic state left."""
    return _LineScan(line, quote, closer, offsets).scan()


def _continued_body(raw):
    """An unquoted body line ending in an odd backslash run continues onto the next line."""
    return (len(raw) - len(raw.rstrip('\\'))) % 2 == 1


def _without_heredoc_bodies(command):
    """Command without heredoc bodies, which the shell never runs as commands."""
    kept, pending, quote, closer, continued = [], [], None, None, False
    for raw in (command or '').split('\n'):
        line = raw.rstrip('\r')
        if pending:
            word, strip_tabs, quoted = pending[0]
            if not continued and (line.lstrip('\t') if strip_tabs else line) == word:
                pending.pop(0)
                continued = False
            else:
                continued = not quoted and _continued_body(raw)
            continue
        kept.append(line)
        found, quote, closer = _scan_line(line, quote, closer)
        if any(word is None for word, _, _ in found):
            return ''
        if not closer:
            pending.extend(found)
    return '\n'.join(kept)


def _shell_commands(command):
    """Split a command line into simple commands without breaking quoted arguments."""
    commands = []
    for line in _lines(_without_heredoc_bodies(command)):
        commands.extend(_line_commands(line))
    return commands


def _shell_reads_stdin(words):
    """Whether a supported shell would read its script from stdin."""
    if not words or os.path.basename(words[0]) not in _SHELLS:
        return False
    options, stdin = words[1:], False
    while options and options[0].startswith(('-', '+')):
        option, options = options[0], options[1:]
        if option == '--':
            break
        if option in {'--help', '--version'}:
            return False
        options, stdin, stop = _shell_option(option, options, stdin)
        if stop:
            return False
    return stdin or not options


def _shell_option(option, options, stdin):
    """Consume one shell option: remaining words, stdin use and whether the shell exits."""
    if option in {'--rcfile', '--init-file'}:
        return options[1:], stdin, False
    if option.startswith('--'):
        return options, stdin, False
    letters = option[1:]
    if 'c' in letters:
        return options, stdin, True
    stdin = stdin or 's' in letters
    if letters.endswith(('o', 'O')):
        options = options[1:]  # -o pipefail / -O extglob consume an option name.
    return options, stdin, False


def _stdin_overridden(tail):
    """Whether a later redirection in this simple command replaces heredoc stdin."""
    tokens = _tokenize(tail)
    for index, token in enumerate(tokens[2:], 2):  # Skip this opener and delimiter.
        if token.quoted:
            continue
        if token in _OPERATORS:
            break
        if token in {'<', '<<', '<<<', '<&', '<>'}:
            descriptor = tokens[index - 1]
            if not descriptor.isdigit() or descriptor == '0':
                return True
    return False


def _heredoc_bodies(command):
    """Bodies plus expansion mode and whether a supported shell reads them as stdin."""
    bodies, pending, quote, closer, continued = [], [], None, None, False
    for number, raw in enumerate(command.split('\n')):
        line = raw.rstrip('\r')
        if pending:
            continued = _consume_heredoc_line(pending, line, raw, continued)
            continue
        found, quote, closer = _scan_line(line, quote, closer, offsets=True)
        if closer:
            continue
        for word, tabs, quoted, offset in found:
            body = _heredoc_body(word, tabs, quoted, offset, line, number, bodies)
            if body is None:
                return bodies
            bodies.append(body)
            pending.append(body)
    return bodies


def _consume_heredoc_line(pending, line, raw, continued):
    """Advance one open heredoc body; report whether the next line continues it."""
    body = pending[0]
    content = _heredoc_content(body, line)
    if not continued and content == body['word']:
        pending.pop(0)
        return False
    body['lines'].append(content)
    return not body['quoted'] and _continued_body(raw)


def _heredoc_content(body, line):
    """The line as the body records it, with `<<-` leading tabs stripped."""
    return line.lstrip('\t') if body['tabs'] else line


def _heredoc_body(word, tabs, quoted, offset, line, number, bodies):
    """One heredoc body record, or None when the delimiter cannot be resolved."""
    if word is None:
        return None
    prefix = line[:offset]
    descriptor = re.search(r'(?:^|[\s;|&])(\d+)$', prefix)
    if descriptor:
        prefix = prefix[:descriptor.start(1)]
    commands = _line_commands(prefix)
    words = _command_words(commands[-1]) if commands else []
    stdin = not descriptor or descriptor[1] == '0'
    consumer = (number, len(commands))
    if stdin:
        _detach_shadowed_script(bodies, consumer)
    return {'word': word, 'tabs': tabs, 'quoted': quoted,
            'script': stdin and _shell_reads_stdin(words) and not _stdin_overridden(line[offset:]),
            'consumer': consumer, 'lines': []}


def _detach_shadowed_script(bodies, consumer):
    """Only the last stdin redirect supplies a shell's script."""
    for previous in bodies:
        if previous['consumer'] == consumer:
            previous['script'] = False


def _assignment(tokens):
    """True when the leading word is a NAME=value prefix, not a command name."""
    return bool(tokens) and not tokens[0].name_quoted and bool(_ASSIGNMENT.fullmatch(tokens[0]))


def _nice_arguments(tokens):
    """Arguments after nice's own options; empty when nice cannot run a command."""
    while tokens:
        option = tokens[0]
        if option in {'-n', '--adjustment'}:
            if len(tokens) < 2 or not _INTEGER.fullmatch(tokens[1]):
                return []
            tokens = tokens[2:]
        elif option.startswith('--adjustment='):
            if not _INTEGER.fullmatch(option.split('=', 1)[1]):
                return []
            tokens = tokens[1:]
        elif option.startswith('-n') and _INTEGER.fullmatch(option[2:]):
            tokens = tokens[1:]
        elif re.fullmatch(r'--?[+-]?\d+', option):
            tokens = tokens[1:]
        elif option == '--':
            return tokens[1:]
        else:
            break
    return tokens


def _timeout_arguments(tokens):
    """Arguments after timeout's own options; empty when timeout cannot run a command."""
    while tokens and tokens[0].startswith('-'):
        option = tokens[0]
        if option == '--':
            tokens = tokens[1:]
            break
        if option.startswith('--'):
            name, _, value = option.partition('=')
            if name in {'--signal', '--kill-after'}:
                if value:
                    tokens = tokens[1:]
                elif len(tokens) > 1:
                    tokens = tokens[2:]
                else:
                    return []
            elif option in {'--verbose', '--foreground', '--preserve-status'}:
                tokens = tokens[1:]
            else:
                return []
            continue
        letters, consumed = option[1:], 1
        while letters:
            letter, letters = letters[0], letters[1:]
            if letter in 'vfp':
                continue
            if letter not in 'sk':
                return []
            if not letters:
                if len(tokens) < 2:
                    return []
                consumed = 2
            letters = ''
        tokens = tokens[consumed:]
    if not tokens or not _DURATION.fullmatch(tokens[0]):
        return []
    return tokens[1:]


def _wrapper_arguments(name, tokens, external=False):
    """Arguments after a wrapper's own options; empty when it cannot run a command."""
    flags, operands, skipped = (_GNU_TIME_OPTIONS if name == 'time' and external
                                else _WRAPPER_OPTIONS[name])
    while tokens and tokens[0].startswith('-'):
        option = tokens[0]
        if name == 'time' and not external and option.quoted:
            break             # the keyword reads only unquoted `-p`/`--` as options
        if option == '--':
            return tokens[1:]
        if option == '-':
            if name == 'env':      # `env -` is `env -i`, not a command named `-`.
                tokens = tokens[1:]
                continue
            break
        if option in skipped:
            return []
        if option in flags:
            tokens = tokens[1:]
            continue
        head, separator, _ = option.partition('=')
        if head in operands:
            if separator:
                tokens = tokens[1:]
            elif len(tokens) > operands[head]:
                tokens = tokens[1 + operands[head]:]
            else:
                return []
            continue
        letters = option[1:]
        if option.startswith('--') or len(letters) < 2:
            return []
        if any('-' + letter in skipped for letter in letters):
            return []
        if all('-' + letter in flags for letter in letters):
            tokens = tokens[1:]
        elif '-' + letters[0] in operands:
            if len(letters) > 1:
                tokens = tokens[1:]
            elif len(tokens) > operands['-' + letters[0]]:
                tokens = tokens[1 + operands['-' + letters[0]]:]
            else:
                return []
        else:
            return []
    return tokens


def _command_words(tokens):
    """Remove shell prefixes and supported wrappers, retaining executable arguments."""
    while tokens and tokens[0] in _RESERVED and not tokens[0].quoted:
        tokens = tokens[1:]
    # `A=1 timeout 5 git ...` assigns for the wrapper, so strip prefixes first.
    while _assignment(tokens):
        tokens = tokens[1:]
    shell = True
    while tokens:
        name = os.path.basename(tokens[0])
        if name not in _WRAPPERS:
            break
        if not shell and name in {'command', 'exec', 'time'}:
            return []
        external = '/' in tokens[0]
        tokens = _without_wrapper_assignments(name, _after_wrapper(name, tokens[1:], external), external)
        shell = name == 'command' or name == 'time' and not external
    return tokens


def _after_wrapper(name, tokens, external):
    """Words a supported wrapper passes on as its command."""
    if name == 'nice':
        return _nice_arguments(tokens)
    if name == 'timeout':
        return _timeout_arguments(tokens)
    return _wrapper_arguments(name, tokens, external)


def _without_wrapper_assignments(name, tokens, external):
    """env, sudo and the time keyword re-read their own assignment prefixes."""
    if name in _ASSIGNING_WRAPPERS:
        # env and sudo re-parse their arguments, so quoting does not hide a prefix.
        while tokens and _ASSIGNMENT.fullmatch(tokens[0]):
            tokens = tokens[1:]
    elif name == 'time' and not external:
        while _assignment(tokens):
            tokens = tokens[1:]
    return tokens


class _SubstitutionScan:
    """End of one static command substitution, respecting its inner quoted words."""

    def __init__(self, command, start, closer):
        self.command, self.index, self.closer = command, start, closer
        self.quote, self.depth, self.end = None, 1, None

    def find(self):
        while self.index < len(self.command):
            if self._step():
                return self.end
        return None

    def _step(self):
        char = self.command[self.index]
        if char == '\\' and self.quote != "'":
            self.index += 2
            return False
        if self.quote:
            if char == self.quote:
                self.quote = None
        elif char in {'"', "'"}:
            self.quote = char
        elif char == self.closer:
            self.depth -= 1
            if not self.depth:
                self.end = self.index
                return True
        elif char == '(' and self.closer == ')':
            self.depth += 1
        self.index += 1
        return False


def _substitution_end(command, start, closer):
    """End of a static command substitution, respecting its inner quoted words."""
    return _SubstitutionScan(command, start, closer).find()


def _command_substitutions(command, *, heredoc=False):
    """Executable substitutions, including double quotes but excluding literal data."""
    quote, index = None, 0
    while index < len(command):
        quote, index, found = _substitution_step(command, index, quote, heredoc)
        if found is not None:
            yield found


def _substitution_step(command, index, quote, heredoc):
    """Consume one character run; return the quote state, next index and any substitution."""
    char = command[index]
    if char == '\\' and quote != "'":
        return quote, index + 2, None
    if not heredoc and _quote_syntax(char, quote):
        return _quote_after(char, quote), index + 1, None
    if not heredoc and not quote and char == '#' and _comment_start(command, index):
        newline = command.find('\n', index)
        return quote, (len(command) if newline < 0 else newline), None
    opener, closer = _substitution_open(command, index, char, quote, heredoc)
    end = _substitution_end(command, index + opener, closer) if opener else None
    if end is None:
        return quote, index + 1, None
    return quote, end, command[index + opener:end]


def _quote_syntax(char, quote):
    """Whether this character belongs to the quote state machine.

    Every character inside single quotes is literal, so it must not be read as
    a substitution opener.
    """
    return quote == "'" or char == quote or not quote and char in {'"', "'"}


def _quote_after(char, quote):
    """The quote state after consuming this quote character."""
    if char == quote:
        return None
    return quote or char


def _comment_start(command, index):
    """An unquoted `#` opens a comment only at a word boundary."""
    return index == 0 or command[index - 1] in ' \t\n;&|('


def _substitution_open(command, index, char, quote, heredoc):
    """Opener length and closing token of a substitution here, else zero length."""
    if char == '`':
        return 1, '`'
    if command.startswith('$(', index) and not command.startswith('$((', index):
        return 2, ')'
    if not quote and not heredoc and command[index:index + 2] in {'<(', '>('}:
        return 2, ')'
    return 0, ''


def executed_commands(command):
    """Static executable words, excluding quoted data and opaque script bodies.

    This shares the evidence parser's bounded shell grammar; it is not a shell
    interpreter or a security boundary for aliases and dynamically built commands.
    """
    pending = [command] if isinstance(command, str) else []
    while pending:
        source = pending.pop()
        pending.extend(_source_fragments(source))
        for tokens in _shell_commands(source):
            tokens = _command_words(tokens)
            if not tokens:
                continue
            if os.path.basename(tokens[0]) in _SHELLS:
                pending.extend(_shell_scripts(tokens))
            else:
                yield tokens


def _source_fragments(source):
    """Substitutions and executable heredoc bodies inside one source string."""
    fragments = list(_command_substitutions(_without_heredoc_bodies(source)))
    for body in _heredoc_bodies(source):
        content = '\n'.join(body['lines'])
        if not body['quoted']:
            fragments.extend(_command_substitutions(content, heredoc=True))
        if body['script']:
            fragments.append(content)
    return fragments


def _shell_scripts(tokens):
    """Inline `sh -c` script arguments, which become their own sources."""
    if len(tokens) > 2 and re.fullmatch(r'-[A-Za-z]*c', tokens[1]):
        return [tokens[2]]
    return []


def _git_arguments(tokens):
    # executed_commands has already resolved wrappers and assignment prefixes.
    if not tokens or os.path.basename(tokens[0]) != 'git':
        return []
    rest = tokens[1:]
    while rest:
        head, separator, _ = rest[0].partition('=')
        if rest[0] in _GIT_GLOBAL_OPTIONS and len(rest) > 1:
            rest = rest[2:]
        elif separator and head in _GIT_GLOBAL_OPTIONS:
            rest = rest[1:]
        elif rest[0] in _GIT_GLOBAL_FLAGS:
            rest = rest[1:]
        else:
            break
    return rest


def _head_read(tokens):
    rest = _git_arguments(tokens)
    if not rest or rest[0] != 'rev-parse':
        return False
    arguments = rest[1:]
    if '--' in arguments and any(word in _HEAD_WORDS
                                 for word in arguments[arguments.index('--'):]):
        return False
    revisions = [a for a in arguments if not a.startswith('-')]
    flags = {a for a in arguments if a.startswith('-')}
    return bool(revisions) and all(r in _HEAD_WORDS for r in revisions) and flags <= _REV_PARSE_FLAGS


def _rev_parse_head(command):
    """True only when a shell segment really invokes `git rev-parse HEAD`."""
    return any(_head_read(tokens) for tokens in executed_commands(command))


def _push_updated_ref(command, output):
    if 'push' not in command:
        return False
    # Git's default and --porcelain formats use different ref-update flags;
    # "=" is up to date and "!" is rejected.
    updated = re.search(r'(?m)^[ \t]*(?:[+*-][ \t]+)?(?:\S+\.{2,3}\S+|\[new [^\]\n]+\])'
                        r'[ \t]+\S+[ \t]+->[ \t]+\S+|^[ *+-]\t[^\t\n]*:[^\t\n]+\t'
                        r'|^[ \t]*-[ \t]+\[deleted\][ \t]+\S+', output)
    if not updated:
        return False
    for tokens in executed_commands(command):
        args = _git_arguments(tokens)
        if args[:1] == ['push'] and not {'--dry-run', '-n'}.intersection(args):
            return True
    return False


def latest_checkout_head(receipts):
    """Read back the last successful local HEAD, including receipts from saved workers."""
    for receipt in reversed(receipts):
        if (receipt.get('tool') == 'bash' and receipt.get('source') == 'tool_result'
                and receipt.get('exitCode') == 0 and not receipt.get('revisionSource')
                and re.fullmatch(_SHA, receipt.get('revision', '')) and _rev_parse_head(receipt.get('command', ''))):
            return receipt['revision']
    return None


def last_clean_checkout(messages, receipts):
    """A cached checkout may replace a failed export only until another workspace write."""
    writes = {'bash', 'run_checks', 'write_file', 'git_clone', 'download_file'}
    local_calls = {c.get('id'): c['function']['name'] for m in messages for c in m.get('tool_calls', [])
                   if c.get('function', {}).get('name') in writes}
    call_id = next((m['tool_call_id'] for m in reversed(messages)
                    if m.get('role') == 'tool' and m.get('tool_call_id') in local_calls), None)
    receipt = next((r for r in reversed(receipts) if r.get('callId') == call_id), {})
    if receipt.get('workingTreeClean') is True:
        if receipt.get('tool') == 'run_checks' and receipt.get('source') == 'tool_result':
            return receipt.get('revision')
        return latest_checkout_head([receipt])
    return None


def _runs_checks(command):
    for words in executed_commands(command):
        name, args = os.path.basename(words[0]), words[1:]
        if '--version' in args or '--help' in args:
            continue
        if _check_invocation(name, args):
            return True
    return False


def _check_scope(directory, commands):
    """Keep distinct test selectors while ignoring coverage instrumentation switches."""
    suites = []
    for words in commands:
        if not words:
            continue
        args = list(words)
        if 'coverage' in args:
            start = args.index('coverage') + 1
            if _coverage_check(args[start:]):
                args = args[args.index('-m', start) + 1:]
        suites.append(args)
    return hashlib.sha256(json.dumps([directory, suites]).encode()).hexdigest()


_PYTHON_FLAGS = {'-u', '-B', '-I', '-E', '-s', '-S', '-O', '-OO', '-q'}
_COVERAGE_FLAGS = {'--branch', '--parallel-mode', '-p', '--timid'}
_PYTHON_NAME = re.compile(r'python(?:\d+(?:\.\d+)*)?')


def _check_invocation(name, args):
    """Whether these resolved words run a test command."""
    if name in {'pytest', 'unittest'}:
        return True
    if _PYTHON_NAME.fullmatch(name):
        return _python_module_check(args)
    if name == 'coverage':
        return _coverage_check(args)
    if name in {'node', 'nodejs'} and args and args[0] == '--test':
        return True
    return _package_test_check(name, args)


def _python_module_check(args):
    """`python -m pytest|unittest` and `python -m coverage run -m ...`."""
    if '-m' not in args:
        return False
    module_index = args.index('-m')
    if any(arg not in _PYTHON_FLAGS for arg in args[:module_index]):
        return False
    module = args[module_index + 1:]
    if module and module[0] in {'pytest', 'unittest'}:
        return True
    return bool(module and module[0] == 'coverage' and _coverage_check(module[1:]))


def _coverage_check(args):
    """`coverage run` with only runner options before its `-m` module."""
    if not args or args[0] != 'run' or '-m' not in args:
        return False
    module_index = args.index('-m')
    if any(arg not in _COVERAGE_FLAGS for arg in args[1:module_index]):
        return False
    module = args[module_index + 1:]
    return bool(module and module[0] in {'pytest', 'unittest'})


def _package_test_check(name, args):
    """npm, pnpm and yarn test scripts."""
    if name not in {'npm', 'pnpm', 'yarn'}:
        return False
    script = args[1:] if args and args[0] in {'run', 'run-script'} else args
    return bool(script and re.fullmatch(r'test(?::[\w-]+)?', script[0]))


_TAP_PREFIX = re.compile(r'^\s*ok \d+ - (.*)$')
_SPEC_PREFIX = '﹣ '


def _node_skips(text):
    """Bound skip annotations from native Node TAP/spec reporters."""
    counts = re.findall(r'(?m)^[#ℹ] skipped (\d+)\s*$', text)
    skips = [skip for skip in map(_skip_annotation, text.splitlines()) if skip]
    if not counts and not skips:
        return {}
    count = max(sum(map(int, counts)), len(skips))
    return {'skipCount': count, 'skippedTests': skips[:16],
            'unknownSkipReasons': max(0, count - sum(s['reason'] is not None for s in skips)),
            **({'skipsTruncated': True} if len(skips) > 16 else {})}


def _skip_annotation(line):
    """Name and reason of one TAP or spec skip line, or None."""
    tap = _tap_skip(line)
    return tap if tap is not None else _spec_skip(line)


def _tap_skip(line):
    """Name and reason from a TAP `ok N - name # SKIP reason` line."""
    head, marker, reason = line.partition('# SKIP')
    if not marker or not head.endswith((' ', '\t')):
        return None
    matched = _TAP_PREFIX.match(head)
    if not matched:
        return None
    return _skip_record(matched[1], reason.strip() or None)


def _spec_skip(line):
    """Name and reason from a `﹣ name (file) # reason` spec line."""
    head, marker, reason = line.rpartition(' # ')
    if not marker:
        return None
    head = head.strip()
    if not head.startswith(_SPEC_PREFIX) or not head.endswith(')'):
        return None
    opening = head.rfind(' (')
    if opening < 0 or ')' in head[opening + 2:-1]:
        return None
    return _skip_record(head[len(_SPEC_PREFIX):opening],
                        None if reason.strip() == 'SKIP' else reason.strip() or None)


def _skip_record(name, reason):
    """One bounded skip record."""
    return {'name': name.strip()[:200], 'reason': reason[:320] if reason else None}


def _pull_reference(data, arguments):
    """Repository and number of the pull request a github call or payload describes."""
    arguments = arguments if isinstance(arguments, dict) else {}
    owner, repo, number = arguments.get('owner'), arguments.get('repo'), arguments.get('pullNumber')
    named = (isinstance(owner, str) and isinstance(repo, str) and re.fullmatch(_NAME, owner)
             and re.fullmatch(_NAME, repo) and type(number) is int and number > 0)
    base = data.get('base') if isinstance(data.get('base'), dict) else {}
    payload_repo = base.get('repo') if isinstance(base.get('repo'), dict) else {}
    full_name = payload_repo.get('full_name')
    if not named and isinstance(full_name, str) and full_name.count('/') == 1:
        owner, repo, number = full_name.split('/')[0], full_name.split('/')[1], data.get('number')
        named = bool(owner and repo and type(number) is int and number > 0)
    if named:
        return f'{owner}/{repo}'.lower(), number
    for link in (data.get('html_url'), data.get('url')):
        match = _PULL_REQUEST_URL.search(link) if isinstance(link, str) else None
        if match:
            return f'{match[1]}/{match[2]}'.lower(), int(match[3])
    return None


def _readiness_detail(key, item):
    value = item.get('value')
    if key == 'ci' and item.get('state') in {'failed', 'unknown'} and isinstance(value, str):
        return value[:120]
    if key.startswith('coverage_') and isinstance(value, dict) and type(value.get('percent')) in (int, float):
        source = {'codecov': 'Codecov ', 'sonar_new_code': 'Sonar fallback '}.get(value.get('source'), '')
        return f"{source}{key.removeprefix('coverage_')} coverage {value['percent']}%"
    if key == 'sonar_new_coverage' and isinstance(value, dict):
        percent = value.get('percent')
        detail = f'{key}={percent}%' if percent is not None else f'{key}=N/A'
        if item.get('state') == 'failed':
            detail += f" uncovered lines={value.get('uncovered_lines')}, conditions={value.get('uncovered_conditions')}"
        return detail
    if key in SONAR_CRITERIA | {'open_review_threads', 'code_scanning_alerts'} and type(value) in (str, int):
        return f'{key}={value}'
    return None


def _readiness_summary(criteria, states):
    details = {key: _readiness_detail(key, item) for key, item in criteria.items()}
    blocking = [f'{key}={value or "unknown"}' for key, value in states.items()
                if value not in {'passed', 'not_configured'}]
    passing = [f'{key}={value}' for key, value in states.items()
               if value in {'passed', 'not_configured'} and (key.startswith('coverage_') or not details.get(key))]
    summary = ''
    for item in [details.pop('ci', None), *blocking, *details.values(), *passing]:
        candidate = ', '.join(filter(None, (summary, item)))
        if len(candidate) <= 320:
            summary = candidate
    return summary


def observe_tool_result(name, arguments, output, call_id):
    if name in {'delegate_task', 'review_checkpoint', 'read_skill', 'read_tool_output', 'read_child_artifact'}:
        return None
    text = redact_text(output)
    exit_match = re.match(r'exit_code=(-?\d+)\n', text)
    body = text[exit_match.end():] if exit_match else text
    try:
        data, _ = json.JSONDecoder().raw_decode(body.lstrip())
    except (ValueError, TypeError):
        data = {}
    data = data if isinstance(data, dict) else {}
    if name == 'run_checks' and (data.get('reused') is True or data.get('executed') is False):
        return None
    command = arguments.get('command', '') if name == 'bash' else ''
    command = command if isinstance(command, str) else ''
    exit_code = int(exit_match[1]) if exit_match else None
    error = bool(data.get('isError') or data.get('error') or exit_code not in (None, 0))
    status, kind, summary = 'observed', None, ''
    revision = None
    content_reference = None
    if name == 'run_checks' and not (error and data.get('exit_code') is None):
        kind = 'checks'
        exit_code = data.get('exit_code')
        summary = str(data.get('summary') or data.get('error') or 'Check command finished; inspect saved output.')
        if data.get('timed_out'):
            status = 'unknown'
        elif data.get('error') or exit_code not in (None, 0) or _CHECK_FAILURE.search(summary):
            status = 'failed'
        sha = data.get('revision')
        unchanged = (isinstance(sha, str) and re.fullmatch(_SHA, sha)
                     and sha == data.get('revision_after') and data.get('dirty') == data.get('dirty_after') == 0)
        if unchanged:
            revision = sha
        argv = arguments.get('command')
        if status == 'observed' and exit_code == 0 and unchanged and isinstance(argv, list) \
                and all(isinstance(item,str) for item in argv) \
                and _runs_checks(shlex.join(argv)) and _pass_summary(summary):
            status = 'passed'
    if name == 'mcp__github__get_file_contents' and not error:
        # MCP renders a loaded resource as a success header, its URI, then the
        # file text. Match only that envelope, never a URI inside file content.
        loaded = re.match(r'^successfully downloaded text file \(SHA: '+_SHA+r'\)\n'
            r'\[repo://('+_NAME+'/'+_NAME+r')/sha/('+_SHA+r')/contents/([^\]\r\n]+)\]\n', body)
        if (loaded and str(arguments.get('ref', '')).lower() == loaded[2].lower()
                and f"{arguments.get('owner')}/{arguments.get('repo')}".lower() == loaded[1].lower()
                and arguments.get('path') == loaded[3]):
            revision = loaded[2].lower()
            content_reference = loaded[1].lower()
            kind, summary = 'revision', 'GitHub file content loaded at immutable revision; PR head is separate.'
    if name == 'prepare_pr_checkout' and re.fullmatch(_SHA, data.get('local_head_at_setup', '')):
        revision = data['local_head_at_setup']
        kind, summary = 'revision', 'Local checkout HEAD verified during PR preparation.'
    if name == 'git_clone':
        # Native git_clone verifies HEAD before emitting this receipt. Do not
        # infer a revision from requested arguments or arbitrary clone logs.
        clone = re.fullmatch(r'(?:cloned to |reused checkout at )[^\n]+\nverified_commit=('
                             +_SHA+r')\nexit_code=0\n\1\n?', text)
        requested = arguments.get('commit_sha')
        if clone and isinstance(requested, str) and clone[1].lower() == requested.lower():
            revision = clone[1].lower()
            exit_code, kind, summary = 0, 'revision', 'Git clone HEAD verified against the requested commit.'
    if name == 'mcp__sonarqube__search_sonar_issues_in_projects' and not error and isinstance(data.get('issues'), list):
        issues = sorted((issue['key'], str(issue.get('status', '')), str(issue.get('severity', '')))
                        for issue in data['issues'] if isinstance(issue, dict) and isinstance(issue.get('key'), str))
        if len(issues) == len(data['issues']):
            paging = data.get('paging')
            total = paging.get('total') if isinstance(paging, dict) else data.get('total')
            if type(total) is not int:
                total = len(issues)
            digest = hashlib.sha256(json.dumps(issues).encode()).hexdigest()
            kind, summary = 'sonar_issues', f'Sonar issues: total={total}, page={digest}'
    if name == 'mcp__github__create_pull_request' and not error:
        target = _pull_reference(data, {**arguments, 'pullNumber': data.get('number')})
        if target and target[0] == f"{arguments.get('owner')}/{arguments.get('repo')}".lower():
            return {'callId': str(call_id)[:128], 'tool': name, 'kind': 'publication', 'source': 'tool_result',
                    'status': 'observed', 'observedAt': datetime.now(timezone.utc).isoformat(),
                    'outputSha256': hashlib.sha256(output.encode()).hexdigest(),
                    'repository': target[0], 'pullRequest': target[1],
                    'summary': 'GitHub returned a PR. Verify its current head and CI.'}
    if name == 'pr_readiness' and not error:
        criteria = data.get('criteria', {})
        scope = arguments.get('coverage_scope')
        if (scope not in ('none', 'patch', 'project') or not isinstance(criteria, dict)
                or data.get('repository') != arguments.get('repository') or data.get('pull_request') != arguments.get('number')
                or not re.fullmatch(_SHA, str(data.get('revision', '')))):
            return None
        required = {'ci', 'mergeable', 'open_review_threads'}
        if scope != 'none':
            required.add('coverage_' + scope)
        security = SONAR_CRITERIA | {'code_scanning_alerts', 'gitguardian'}
        if arguments.get('sonar_project') or arguments.get('discover_sonar_project') or SONAR_CRITERIA & criteria.keys():
            required.update(security)
        if arguments.get('require_gitguardian'):
            required.add('gitguardian')
        states = {k: criteria.get(k, {}).get('state') for k in sorted(required | criteria.keys())}
        optional_guardian = states.get('gitguardian') == 'not_configured' and not arguments.get('require_gitguardian')
        passed = data.get('current') is True and data.get('ready') is True and all(
            v == 'passed' or (k == 'gitguardian' and optional_guardian)
            or (k == 'ci' and scope == 'none' and v == 'not_configured') for k, v in states.items())
        lifecycle = (criteria.get('mergeable') or {}).get('value')
        closed = isinstance(lifecycle, dict) and lifecycle.get('state') == 'closed'
        lifecycle_fields = {}
        if closed:
            pr_state = 'merged' if lifecycle.get('merged') is True else 'closed'
            lifecycle_fields['pullRequestState'] = pr_state
            # A merged PR is never a candidate for another merge or publication.
            # Verify its quality criteria separately, retaining unknown and missing checks.
            states.pop('mergeable')
            if pr_state == 'merged' and data.get('current') is True and all(
                    v == 'passed' or (k == 'gitguardian' and optional_guardian) for k, v in states.items()):
                lifecycle_fields['mergedChecksPassed'] = True
        summary = _readiness_summary(criteria, states)
        if closed:
            summary = f'PR {pr_state}, {summary}'[:320]
        return {'callId': str(call_id)[:128], 'tool': name, 'kind': name, 'source': 'tool_result',
                'status': 'passed' if passed else 'failed', 'observedAt': datetime.now(timezone.utc).isoformat(),
                'outputSha256': hashlib.sha256(output.encode()).hexdigest(), 'revision': data['revision'].lower(),
                'repository': data['repository'].lower(), 'pullRequest': data['pull_request'],
                'coverageScope': scope, 'minimumCoverage': data['minimum_coverage'],
                'ciState': states.get('ci') or 'unknown',
                'issuesChecked': security <= criteria.keys(),
                **({'gitGuardianState': states['gitguardian']} if 'gitguardian' in states else {}),
                **({'baseRevision': data['base_revision'].lower()}
                   if re.fullmatch(_SHA, str(data.get('base_revision', ''))) else {}),
                **lifecycle_fields,
                **({'revisionSource': 'pr_assessment'} if data.get('current') is True else {}),
                'summary': summary}
    if name == 'bash':
        failure = _CHECK_FAILURE.search(text)
        checks = failure or _check_summary(text)
        if checks and _runs_checks(command):
            kind, summary = 'checks', checks[0].strip()
            if error or failure:
                status = 'failed'
            elif exit_code == 0 and _pass_summary(text):
                status = 'passed'
        elif exit_code == 0 and _push_updated_ref(command, text):
            kind, summary = 'publication', 'Git push returned a remote-ref update; verify the remote head and CI.'
        elif exit_code == 0 and re.search(r'\bgit\b[^\n;|&]*\bcommit\b', command) and re.search(r'(?m)^\[[^\]\n]+ [a-f0-9]{7,40}\]', text):
            kind, summary = 'commit', 'Git commit returned successfully; publication is separate.'
        if _rev_parse_head(command):
            observed = {sha.lower() for sha in re.findall(
                r'(?m)^(?:(?:HEAD|REV|REVISION|HEAD_SHA)=)?('+_SHA+r')\s*$', text)}
            revision = next(iter(observed)) if len(observed) == 1 else None
            if revision and kind is None:
                kind, summary = 'revision', 'Git HEAD read-back observed.'
    if kind == 'checks' and revision and name == 'bash':
        # A combined shell transcript cannot tie a check to a revision across writes.
        if any(args and args[0] not in {'rev-parse', 'status', 'diff', 'log', 'show', 'ls-files'}
               for words in executed_commands(command) if (args := _git_arguments(words))):
            revision = None
    if name.startswith(('mcp__github__', 'github_')) or (name == 'bash' and exit_code == 0
            and re.fullmatch(r'\s*gh\s+pr\s+(?:view|checks)\b[^;&|<>$`\n]*', command)):
        head = data.get('head', {})
        sha = head.get('sha') if isinstance(head, dict) else head
        sha = sha or data.get('headRefOid')
        if name.endswith('get_commit'):
            sha = data.get('sha')
        if isinstance(sha, str) and re.fullmatch(_SHA, sha):
            revision = sha.lower()
            kind, summary = kind or 'revision', summary or 'Revision read-back observed in tool result.'
        pr_checks = (name == 'mcp__github__pull_request_read' and arguments.get('method') == 'get_check_runs'
                     and isinstance(data.get('check_runs'), list))
        workflow_page = data.get('workflow_runs') if name == 'mcp__github__actions_list' else None
        if isinstance(workflow_page, dict) and isinstance(workflow_page.get('workflow_runs'), list):
            records = [run for run in workflow_page['workflow_runs'] if isinstance(run, dict)]
            count, total = len(records), workflow_page.get('total_count')
            listed = f'{count} of {total}' if type(total) is int and total > count else str(count)
            kind, summary = 'ci', f'Listed {listed} workflow runs.'
            if records:
                result, detail = ci_result(records)
                summary += (' All listed workflow runs finished successfully, neutral or skipped.'
                            if result == 'passed' else ' ' + detail)
                sha = records[0].get('head_sha')
                if isinstance(sha, str) and re.fullmatch(_SHA, sha) and all(r.get('head_sha') == sha for r in records):
                    revision = sha.lower()
        elif pr_checks or re.search(r'"conclusion"\s*:', text):
            kind, summary = 'ci', 'GitHub check-run results observed; inspect individual conclusions.'
            records = data.get('check_runs', data.get('statusCheckRollup', []))
            records = [r for r in records if isinstance(r, dict)] if isinstance(records, list) else []
            status, summary = ci_result(records)
            if type(data.get('total_count')) is int and data['total_count'] > len(records) and status == 'passed':
                status, summary = 'observed', 'Additional check runs were not returned on this page.'
            if pr_checks and not error:
                if not records:
                    summary = 'No check runs returned for this PR head.'
                sha = records[0].get('head_sha') if records else None
                if isinstance(sha, str) and re.fullmatch(_SHA, sha) and all(r.get('head_sha') == sha for r in records):
                    revision = sha.lower()
    if error:
        kind = kind or 'blocker'
        timed_out = name == 'bash' and str(data.get('error', '')).startswith('command timed out')
        status = 'unknown' if data.get('outcome_unknown') or timed_out else 'failed'
        summary = (f'exit_code={exit_code}; {summary}' if kind == 'checks' else
                   ('Shell command timed out; reconcile effects using the saved tool output.' if timed_out
                    else 'Shell execution failed; inspect the saved tool output.')
                   if name == 'bash' and 'partial output' in str(data.get('error', ''))
                   else str(data.get('error') or f'Tool returned exit code {exit_code}')[:320])
    if kind is None:
        return None
    if kind == 'checks' and status == 'failed':
        output_tail = data.get('output_tail') if name == 'run_checks' else body
        if isinstance(output_tail, str):
            failed_test = re.search(r'(?m)^(?:FAILED|ERROR) (\S{1,240}::[^\n]{1,240})', output_tail)
            if failed_test:
                summary = f"{summary} | {failed_test[1].split(' - ', 1)[0]}"
    receipt = {'callId':str(call_id)[:128], 'tool':name[:160], 'kind':kind, 'status':status,
        'source':'tool_result', 'observedAt':datetime.now(timezone.utc).isoformat(),
        'outputSha256':hashlib.sha256(output.encode()).hexdigest(),
        'summary':summary[:320]}
    if kind == 'ci' and name == 'mcp__github__pull_request_read' and arguments.get('method') == 'get_check_runs' and not error:
        records = data.get('check_runs')
        if isinstance(records, list) and (revision or all(isinstance(r, dict) and not r.get('head_sha') for r in records)):
            if pull := _pull_reference(data, arguments):
                receipt.update(revisionSource='pr_checks', repository=pull[0], pullRequest=pull[1])
    if revision:
        receipt['revision'] = revision
        if content_reference:
            receipt['revisionSource'] = 'repository_content'
            receipt['repository'] = content_reference
        elif data.get('headRefOid') or isinstance(data.get('head'),dict) and data['head'].get('sha'):
            receipt['revisionSource'] = 'pr_head'
            base = data.get('baseRefOid') or (data['base'].get('sha') if isinstance(data.get('base'), dict) else None)
            if isinstance(base, str) and re.fullmatch(_SHA, base):
                receipt['baseRevision'] = base.lower()
            pull = _pull_reference(data, arguments)
            if pull:
                receipt['repository'], receipt['pullRequest'] = pull
    if exit_code is not None:
        receipt['exitCode'] = exit_code
    dirty = re.findall(r'(?m)^DIRTY(?:_COUNT)?=(\d+)\s*$', text)
    if (not dirty and name == 'bash' and revision
            and re.search(r'\bgit\s+status\s+--porcelain\s*\|\s*wc\s+-l\s*$', command)):
        count = re.fullmatch(re.escape(revision) + r'\s*\n[ \t]*(\d+)\s*', body.strip())
        if count:
            dirty = [count[1]]
    if dirty:
        receipt['workingTreeClean'] = all(int(value) == 0 for value in dirty)
    if name == 'run_checks':
        receipt['workingTreeClean'] = data.get('dirty') == 0 and data.get('dirty_after') == 0
        if revision and isinstance(data.get('suite_key'), str) and re.fullmatch('[a-f0-9]{64}', data['suite_key']):
            receipt['suiteKey'] = data['suite_key']
        path = data.get('output_path')
        if isinstance(path, str) and re.fullmatch(r'\.tool-results/[a-f0-9]{32}\.txt', path):
            receipt['outputArtifact'] = path
        argv = arguments.get('command')
        if isinstance(argv, list) and all(isinstance(item,str) for item in argv):
            command = shlex.join(argv)
            if kind == 'checks':
                receipt['checkScope'] = _check_scope(arguments.get('directory'), [argv])
    if command:
        directory = arguments.get('directory', arguments.get('workdir')) if name == 'bash' else None
        if kind == 'checks' and name == 'bash':
            receipt['checkScope'] = _check_scope(directory, executed_commands(command))
        if isinstance(directory, str) and directory:
            command = f'cd -- {shlex.quote(directory)} && {command}'
        receipt['command'] = redact_text(command)[:512]
        receipt['commandTruncated'] = len(command) > 512
        receipt['commandSha256'] = hashlib.sha256(command.encode()).hexdigest()
    if kind == 'checks':
        receipt.update(_node_skips(text))
        if name == 'bash' and exit_code == 0 and _push_updated_ref(command, text):
            receipt['updatedRemoteRef'] = True
    if status == 'unknown':
        receipt['outcomeUnknown'] = True
    artifact = re.search(r'Full output: (\.tool-results/[a-f0-9]{32}\.txt)', text)
    if artifact:
        receipt['outputArtifact'] = artifact[1]
    refs = re.findall(r'https://github\.com/[\w.-]+/[\w.-]+/(?:commit/[a-f0-9]{40}|pull/\d+|actions/runs/\d+(?:/job/\d+)?)', text)
    if refs:
        receipt['references'] = list(dict.fromkeys(refs))[:4]
    return receipt


def retain_evidence(existing, receipt):
    # The call ID deduplicates progress forwarded through several coordinators.
    key = (receipt['callId'], receipt['observedAt'])
    retained = [r for r in existing if (r.get('callId'), r.get('observedAt')) != key] + [receipt]
    if len(retained) <= MAX_RECEIPTS:
        return retained
    # Keep the latest results for this run through long stretches of read-only work.
    latest = {r['kind']: i for i, r in enumerate(retained)
              if r.get('runId') == receipt.get('runId')
              and r.get('kind') in {'publication', 'checks', 'ci', 'pr_readiness'}}
    keep = set(latest.values())
    remaining = [i for i in reversed(range(len(retained))) if i not in keep]
    keep.update(remaining[:max(0, MAX_RECEIPTS - len(keep))])
    return [retained[i] for i in sorted(keep)]


def evidence_event(message):
    """Accept only the small receipt contract, never arbitrary trace payloads."""
    try:
        event = json.loads(message)
    except (ValueError, TypeError):
        return None
    value = event.get('receipt') if isinstance(event, dict) and event.get('event') == 'work_evidence' else None
    if not isinstance(value, dict) or value.get('source') != 'tool_result':
        return None
    if value.get('kind') not in {'commit','publication','revision','checks','ci','blocker','pr_readiness','sonar_issues'} or value.get('status') not in {'observed','passed','failed','unknown'}:
        return None
    result = {}
    for key, size in (('callId',128),('tool',160),('kind',32),('status',32),('source',32),
                      ('summary',320),('observedAt',64),('command',512),('commandSha256',64),('outputSha256',64),
                      ('suiteKey',64),('checkScope',64),('runId',64)):
        if isinstance(value.get(key), str):
            result[key] = redact_text(value[key])[:size]
    if not all(result.get(k) for k in ('callId','tool','observedAt','summary')):
        return None
    if isinstance(value.get('revision'), str) and re.fullmatch(_SHA, value['revision']):
        result['revision'] = value['revision'].lower()
    if value.get('revisionSource') in {'pr_head', 'repository_content', 'pr_assessment', 'pr_checks'}:
        result['revisionSource'] = value['revisionSource']
        if isinstance(value.get('baseRevision'), str) and re.fullmatch(_SHA, value['baseRevision']):
            result['baseRevision'] = value['baseRevision'].lower()
    if result['kind'] == 'pr_readiness' and result['tool'] == 'pr_readiness':
        if value.get('gitGuardianState') in ('passed', 'failed', 'unknown', 'not_configured'):
            result['gitGuardianState'] = value['gitGuardianState']
        if value.get('ciState') in ('passed', 'failed', 'unknown', 'not_configured'):
            result['ciState'] = value['ciState']
        if value.get('pullRequestState') in ('merged', 'closed'):
            result['pullRequestState'] = value['pullRequestState']
            if value['pullRequestState'] == 'merged' and value.get('mergedChecksPassed') is True:
                result['mergedChecksPassed'] = True
        if value.get('coverageScope') in ('none', 'project', 'patch') and type(value.get('minimumCoverage')) in (int, float):
            result.update(coverageScope=value['coverageScope'], minimumCoverage=value['minimumCoverage'],
                          issuesChecked=value.get('issuesChecked') is True)
    if 'revisionSource' in result or value.get('kind') in {'publication', 'pr_readiness'}:
        if isinstance(value.get('repository'), str) and re.fullmatch(_NAME + '/' + _NAME, value['repository']):
            result['repository'] = value['repository'].lower()
        if type(value.get('pullRequest')) is int and value['pullRequest'] > 0:
            result['pullRequest'] = value['pullRequest']
    if type(value.get('exitCode')) is int:
        result['exitCode'] = value['exitCode']
    if type(value.get('workingTreeClean')) is bool:
        result['workingTreeClean'] = value['workingTreeClean']
    for key in ('skipCount', 'unknownSkipReasons'):
        if type(value.get(key)) is int and value[key] >= 0:
            result[key] = value[key]
    if isinstance(value.get('skippedTests'), list):
        result['skippedTests'] = [
            {'name': redact_text(item['name'])[:200],
             'reason': redact_text(item['reason'])[:320] if isinstance(item.get('reason'), str) else None}
            for item in value['skippedTests'][:16] if isinstance(item, dict)
            and isinstance(item.get('name'), str)]
    if value.get('skipsTruncated') is True:
        result['skipsTruncated'] = True
    if value.get('outcomeUnknown') is True:
        result['outcomeUnknown'] = True
    if value.get('commandTruncated') is True:
        result['commandTruncated'] = True
    if isinstance(value.get('outputArtifact'), str) and re.fullmatch(r'\.tool-results/[a-f0-9]{32}\.txt', value['outputArtifact']):
        result['outputArtifact'] = value['outputArtifact']
    if isinstance(value.get('references'), list):
        result['references'] = [ref for ref in value['references'][:4] if isinstance(ref, str)
            and len(ref) <= 400 and re.fullmatch(r'https://github\.com/[\w./-]+', ref)]
    return result


def reusable_checks(receipts, revision):
    """Only run_checks measures HEAD and tree state on both sides of the command."""
    if not isinstance(revision, str) or not re.fullmatch(_SHA, revision):
        return []
    return [r for r in receipts if isinstance(r, dict) and r.get('source') == 'tool_result'
            and r.get('kind') == 'checks' and r.get('status') == 'passed'
            and r.get('revision') == revision.lower() and r.get('exitCode') == 0
            and r.get('tool') == 'run_checks' and r.get('workingTreeClean') is True]

_RAN_TESTS = re.compile(r'Ran \d+ tests?(?: in [\d.]+s)?')
_TESTS_PASSED = re.compile(r'\d+ passed(?:, \d+ failed)?')
_FAILED_SUMMARY = re.compile(r'FAILED \([^\n)]{0,80}\)')
_CHECK_FAILURE = re.compile(
    r'\b[1-9]\d* (?:failed|errors?)\b(?:, \d+ passed)?|FAILED \([^\n)]{0,80}\)'
    r'|^(?:EXIT_CODE|PYTEST_EXIT|NODE_EXIT|TEST_EXIT)=-?[1-9]\d*[ \t]*$'
    r'|^(?:#|ℹ) (?:fail|cancelled) [1-9]\d*[ \t]*$', re.MULTILINE)
_NODE_PASS = re.compile(r'[#ℹ] pass \d+')
_OK_SUMMARY = re.compile(r'(?m)^OK(?:\s|$)')


def _earliest(text, patterns):
    """The earliest match among several patterns, keeping their declared order on ties."""
    matches = [match for match in (pattern.search(text) for pattern in patterns) if match]
    return min(matches, key=lambda match: match.start()) if matches else None


def _check_summary(text):
    """The first test-summary fragment in a check output, if any."""
    return _earliest(text, (_RAN_TESTS, _TESTS_PASSED, _FAILED_SUMMARY, _NODE_PASS))


def _pass_summary(text):
    """The first success marker in a check output, if any."""
    return _earliest(text, (_OK_SUMMARY, _TESTS_PASSED, _NODE_PASS))
