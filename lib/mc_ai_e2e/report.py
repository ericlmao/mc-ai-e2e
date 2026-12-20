"""`do --report NAME`: the steps' results as JUnit XML and JSON in the run's evidence dir.

A step is recorded by its parsed subcommand and, for subcommands that take no free text, its
arguments; the text of cmd, say, console, run and mc steps (commands, chat, recipe values, tool
arguments) can hold passwords or tokens and is never written, nor is any step's output."""
import datetime
import json
import os
import re
import shlex
import xml.etree.ElementTree as ET
from pathlib import Path

NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}')
# subcommands whose arguments are slots, selectors, regexes and flags, not text sent anywhere
SHOWN_ARGS = ('chat', 'screen', 'click', 'drag', 'close', 'inv', 'item', 'hud', 'hotbar', 'expect',
              'look', 'entities', 'block', 'rejoin', 'hover', 'log')
LABEL_CHARS = 200
# not allowed in XML 1.0 (and unreadable in a CI page): C0 controls, DEL, C1, surrogates, U+FFFE/F
CONTROL = re.compile('[\x00-\x1f\x7f-\x9f\ud800-\udfff\ufffe\uffff]')


def paths(evidence_dir, name):
    """(xml path, json path) of report NAME in the evidence dir. Raises ValueError for a name that
    is not a plain file name."""
    if not NAME.fullmatch(name or ''):
        raise ValueError(f'bad report name {name!r} (letters, digits, _ . -; at most 64; no path)')
    base = Path(evidence_dir).resolve()
    out = (base / f'{name}.junit.xml', base / f'{name}.report.json')
    if any(p.parent != base for p in out):
        raise ValueError(f'report {name!r} would leave the evidence dir')
    return out


def clean(text):
    """Text safe for XML and a CI page: control characters as \\xNN (\\uNNNN)."""
    return CONTROL.sub(lambda m: f'\\x{ord(m.group()):02x}' if ord(m.group()) < 0x100
                       else f'\\u{ord(m.group()):04x}', str(text))


def label(head, args):
    """A parsed step (its subcommand and arguments) as the report shows it; the arguments of
    cmd, say, console, run and mc are left out."""
    text = f'{head} {shlex.join(args)}' if head in SHOWN_ARGS and args else head + (' …' if args else '')
    text = clean(text)
    return text if len(text) <= LABEL_CHARS else text[:LABEL_CHARS - 1] + '…'


def document(name, run, player, results, started, seconds, code):
    """The JSON report. results: [{step (a label()), status: passed|failed|skipped, exit?, seconds?,
    note?, reason?}]."""
    counts = {s: sum(1 for r in results if r['status'] == s) for s in ('passed', 'failed', 'skipped')}
    return {'name': name, 'run': run, 'player': player, 'started': started, 'seconds': round(seconds, 3),
            'exit': code, 'tests': len(results), **counts,
            'steps': [{'index': i + 1, **r} for i, r in enumerate(results)]}


def junit(doc):
    """The JUnit XML of a JSON report (document())."""
    attrs = {'tests': str(doc['tests']), 'failures': str(doc['failed']), 'errors': '0',
             'skipped': str(doc['skipped']), 'time': f'{doc["seconds"]:.3f}'}
    suites = ET.Element('testsuites', {'name': 'mc-ai-e2e do', **attrs})
    suite = ET.SubElement(suites, 'testsuite', {'name': clean(doc['name']), **attrs,
                                                'timestamp': doc['started'][:19]})
    props = ET.SubElement(suite, 'properties')
    for key in ('run', 'player'):
        ET.SubElement(props, 'property', {'name': key, 'value': clean(doc[key] or '')})
    width = len(str(doc['tests']))
    for s in doc['steps']:
        case = ET.SubElement(suite, 'testcase', {'classname': f'mc-ai-e2e.do.{clean(doc["name"])}',
                                                 'name': f'{s["index"]:0{width}d} {s["step"]}',
                                                 'time': f'{s.get("seconds", 0):.3f}'})
        if s['status'] == 'failed':
            ET.SubElement(case, 'failure', {'type': 'exit', 'message': f'exit {s["exit"]}'
                                                                       + (f' ({s["note"]})' if s.get('note') else '')})
        elif s['status'] == 'skipped':
            ET.SubElement(case, 'skipped', {'message': s.get('reason') or 'not run'})
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(suites, encoding='unicode') + '\n'


def write(path, text):
    """Replace path with text: a new temp file in the same dir (never through a link), renamed."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f'.{path.name}.{os.getpid()}.tmp')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0), 0o644)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def save(evidence_dir, name, doc):
    """Write both files; (xml path, json path)."""
    xml_path, json_path = paths(evidence_dir, name)
    write(xml_path, junit(doc))
    write(json_path, json.dumps(doc, indent=2, ensure_ascii=False) + '\n')
    return xml_path, json_path


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds')
