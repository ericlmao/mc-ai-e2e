"""The guide names only commands and flags that exist: every `mc-ai-e2e <command> ... --flag` mention
in docs/guide.md (code lines, inline code, command table rows) is checked against the parser.
Run: python3 -m unittest discover -s tests"""
import argparse
from pathlib import Path
import re
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lib'))

from mc_ai_e2e import cli, common  # noqa: E402

FLAG = re.compile(r'(?<![\w-])--[a-z][a-z0-9-]*')


def commands():
    """{command: the flags its --help names}, plus the global options under ''. Commands that take
    the rest of the line (cmd, say, console, mc) parse some flags themselves; their help names them."""
    p = cli.parser()
    sub = next(a for a in p._actions if isinstance(a, argparse._SubParsersAction))
    out = {name: {s for a in sp._actions for s in a.option_strings} | set(FLAG.findall(sp.format_help()))
           for name, sp in sub.choices.items()}
    for line in sub._choices_actions:  # the one-line help `mc-ai-e2e --help` shows per command
        out[line.dest] |= set(FLAG.findall(line.help or ''))
    out[''] = {s for a in p._actions for s in a.option_strings}
    return out


def segments(text):
    """(line number, text) of every place a command can be named: each code-block line, each table
    row, and each inline code span elsewhere."""
    fence = False
    for n, line in enumerate(text.splitlines(), 1):
        if line.startswith('```'):
            fence = not fence
            continue
        if fence:
            yield n, line.split('#', 1)[0] if not line.lstrip().startswith('#') else ''
        elif line.startswith('|'):
            yield n, line
        else:
            for span in re.findall(r'`([^`]+)`', line):
                yield n, span


def problems(text, known):
    """Mentions of a command or flag that the parser does not have, as readable lines."""
    out = []
    for n, seg in segments(text):
        if seg.startswith('|'):
            cells = re.split(r'(?<!\\)\|', seg)
            names = [x.split()[0] for x in re.findall(r'`([^`]+)`', cells[1])] if len(cells) > 1 else []
            row = tuple(x for x in names if x in known)
            pieces = []
            for span in re.findall(r'`([^`]+)`', seg):  # a span naming a command speaks of that one
                words = span.split()
                own = words[0] if words and words[0] in known and words[0] not in row else None
                pieces.append(((own,) if own else row, span))
        else:
            pieces = []
            for part in re.split(r';|&&|\|\|', seg):
                for step in re.findall(r"--do '([^']*)'", part):  # a shot step is its own command
                    words = step.split()
                    if words and words[0] in known:
                        pieces.append(((words[0],), step))
                part = re.sub(r"--do '[^']*'", '--do', part)
                words = part.split()
                if words and words[0] == 'mc-ai-e2e':
                    if len(words) > 1 and words[1].startswith('<'):  # mc-ai-e2e <command> --help
                        continue
                    if len(words) < 2 or words[1] not in known:
                        out.append(f'line {n}: unknown command in {part.strip()!r}')
                        continue
                    pieces.append(((words[1],), part))
                elif words and words[0] in known:
                    pieces.append(((words[0],), part))
        for names, part in pieces:
            if not names:
                continue
            for flag in FLAG.findall(part):
                if not any(flag in known[c] for c in names) and flag not in known['']:
                    out.append(f'line {n}: {"/".join(names)} has no {flag}')
    return out


class GuideTest(unittest.TestCase):
    def test_every_command_and_flag_in_the_guide_exists(self):
        self.assertEqual(problems(common.GUIDE.read_text(), commands()), [])

    def test_the_check_catches_a_stale_flag_and_command(self):
        text = 'Run `mc-ai-e2e up --nope`.\n```bash\nmc-ai-e2e frobnicate R\n```\n| `cmd R --gone` | x |\n'
        self.assertEqual(problems(text, commands()), ['line 1: up has no --nope',
                                                      "line 3: unknown command in 'mc-ai-e2e frobnicate R'",
                                                      'line 5: cmd has no --gone'])


if __name__ == '__main__':
    unittest.main()
