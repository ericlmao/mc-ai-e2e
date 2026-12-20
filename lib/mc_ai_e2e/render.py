"""Pure renderers for the files a run writes: server.properties, bukkit.yml, server YAML files,
client options."""
import json
import re


def server_overrides(config, ports, rcon_password):
    """The server.properties keys a run forces: config overrides plus the slot's ports."""
    props = {k: str(v) for k, v in config['server_properties'].items()}
    props.update({'server-port': str(ports['server']), 'rcon.port': str(ports['rcon']),
                  'rcon.password': rcon_password, 'enable-rcon': 'true',
                  'server-ip': '127.0.0.1', 'query.port': str(ports['server'])})
    return props


def render_properties(base_text, overrides):
    """Replace existing keys in a .properties text and append the missing ones, in order."""
    out, seen = [], set()
    for line in base_text.splitlines():
        stripped = line.strip()
        key = stripped.split('=', 1)[0].strip() if '=' in stripped else None
        if key and not stripped.startswith(('#', '!')) and key in overrides:
            out.append(f'{key}={overrides[key]}')
            seen.add(key)
        else:
            out.append(line)
    out += [f'{k}={v}' for k, v in overrides.items() if k not in seen]
    return '\n'.join(out) + '\n'


def render_bukkit_settings(settings):
    """A minimal bukkit.yml holding only settings.*; Bukkit fills in the defaults on boot."""
    lines = ['settings:']
    for key, value in settings.items():
        text = ('true' if value else 'false') if isinstance(value, bool) else json.dumps(value)
        lines.append(f'  {key}: {text}')
    return '\n'.join(lines) + '\n'


YAML_KEY = re.compile(r'^( *)([\w.-]+):(.*?)(\r?\n?)$')


def yaml_scalar(value):
    """A [server_files] value as YAML text: booleans in lower case, everything else verbatim."""
    return ('true' if value else 'false') if isinstance(value, bool) else str(value)


def patch_yaml(text, values):
    """Set scalar keys of a block-style YAML text by dotted path ({'spark.enabled': False}),
    keeping every other line, comment and the layout. Returns (text, missing paths): a path the
    file does not have (or that is a mapping, not a scalar) is reported, never added, so a
    setting Paper renamed is noticed rather than silently ignored."""
    lines, stack, seen = text.splitlines(keepends=True), [], set()
    for i, line in enumerate(lines):
        m = YAML_KEY.match(line)
        if not m:
            continue
        indent, key, rest, eol = len(m.group(1)), m.group(2), m.group(3), m.group(4)
        while stack and stack[-1][0] >= indent:
            stack.pop()
        path = '.'.join([k for _, k in stack] + [key])
        if path in values and rest.strip() and not rest.strip().startswith('#'):
            lines[i] = f'{m.group(1)}{key}: {yaml_scalar(values[path])}{eol}'
            seen.add(path)
        stack.append((indent, key))
    return ''.join(lines), sorted(set(values) - seen)


def render_options(options):
    return ''.join(f'{k}:{v}\n' for k, v in options.items())


def render_debugbridge(port):
    return json.dumps({'port': port, 'developer_mode_accepted': True,
                       'session_control_enabled': True, 'run_command_enabled': True,
                       'web_ui_enabled': False}) + '\n'


def render_packet_logger():
    """Fabric Packet Logger's config: logging off and to files; `packets start` turns it on in the
    running client and chooses the packets."""
    return json.dumps({'logPackets': False, 'logMode': 'FILE', 'deepLogging': True,
                       'selectedS2CPackets': [], 'selectedC2SPackets': [], 'loggingKeybind': -1}, indent=2) + '\n'
