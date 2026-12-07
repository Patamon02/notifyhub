"""Install native continuation from the local GUI into a stable desktop runtime."""
import json
import os
import re
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

from . import dsh_install, gateway_install, installer
from .config import load_config
from .runtime import BRAND_LOGOS, launcher_path
from .state import state_lock


def native_config_path(config_file):
    path = Path(config_file)
    gateway = path.with_name('gateway.json')
    if gateway.exists():
        return gateway
    return path.with_name('native-bridge.json' if path.name == 'config.json' else path.stem + '.native.json')


def runtime_path():
    return Path.home() / '.local/share/notifyhub/native-bridge'


def _python(runtime):
    return runtime / '.venv' / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')


def _patch_profile(text, notify_command, command, enabled):
    first = next((line.strip() for line in text.splitlines() if line.strip() and not line.lstrip().startswith('#')), '')
    if first and not first.startswith('- '):
        raise ValueError('desktop 的 cordis.patch.yml 不是块式列表，请先按原生插件说明整理配置。')
    chunks = re.split(r'(?m)(?=^- )', text)

    def rows(plugin_id):
        match = re.compile(r'''(?m)^- id:\s*["']?''' + re.escape(plugin_id) + r'''["']?\s*(?:#.*)?$''')
        return [index for index, chunk in enumerate(chunks) if match.search(chunk)]

    existing = rows('dsh-notifyhub')
    legacy = rows('notifyhub-native-bridge')
    if len(existing) > 1 or len(legacy) > 1:
        raise ValueError('desktop 存在重复的原生续聊配置，请先清理重复项。')
    block = ('- id: dsh-notifyhub\n  config:\n    enabled: true\n'
             '    command: ' + json.dumps(notify_command, ensure_ascii=False) + '\n'
             '    continuation:\n      enabled: ' + str(enabled).lower() + '\n'
             '      command: ' + json.dumps(command, ensure_ascii=False) + '\n')
    for index in existing + legacy:
        found = re.search(r'(?m)^ {4,6}(state_path:.*)$', chunks[index])
        if found:
            block += '      ' + found.group(1) + '\n'
            break
    if legacy:
        chunks[legacy[0]] = ''
    if existing:
        chunks[existing[0]] = block
        return ''.join(chunks)
    return ''.join(chunks).rstrip() + '\n\n' + block


def _dependencies(profile):
    try:
        return json.loads(profile.with_name('package.json').read_text(encoding='utf-8')).get('dependencies') or {}
    except (OSError, ValueError):
        return {}


def status(config_file):
    target = native_config_path(config_file)
    bridge = load_config(target).get('bridge') or {}
    home = Path(os.environ.get('DSH_HOME', '~/.dsh')).expanduser()
    desktop = home / 'profiles/desktop'
    deps = _dependencies(desktop / 'cordis.patch.yml')
    unified = (desktop / 'node_modules/dsh-notifyhub/lib/native-bridge.js').is_file()
    return {'installed': unified or 'dsh-notifyhub-native-bridge' in deps,
            'independent_gateway': target.name == 'gateway.json' or bool(bridge.get('gateway_enabled')),
            'configured': target.exists(),
            'enabled': bool(bridge.get('enabled')),
            'selected_engines': [name for name in gateway_install.ENGINES
                                 if bridge.get(name + '_enabled', name == 'dsh' and bool(bridge.get('enabled')))],
            'dsh_enabled': bool(bridge.get('enabled') and bridge.get('dsh_enabled', True)),
            'antigravity_enabled': bool(bridge.get('enabled') and bridge.get('antigravity_enabled')),
            'allow_open_ids': bridge.get('allow_open_ids', []),
            'card_actions': bool(bridge.get('card_actions')), 'codex_enabled': bool(bridge.get('enabled') and bridge.get('codex_enabled')), 'config_path': str(target),
            'runtime_ready': _python(runtime_path()).is_file()}


def _write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + '.install-' + uuid.uuid4().hex)
    fd = os.open(str(temp), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as handle:
        handle.write(content)
    os.replace(temp, path)


def _run(command, timeout=180):
    result = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError('安装命令失败：' + (result.stderr or result.stdout or '未知错误')[-600:])
    return result


def install_gateway_adapter(config_file):
    target = gateway_install.gateway_path(config_file)
    if not target.exists() or not load_config(target)["bridge"].get("dsh_enabled"):
        raise ValueError("请先在独立网关设置中选择 dsh 并保存。")
    home = Path(os.environ.get("DSH_HOME", "~/.dsh")).expanduser()
    profile = home / "profiles/desktop/cordis.patch.yml"
    launcher = [sys.executable, *(["-X", "utf8"] if os.name == "nt" else []), str(launcher_path())]
    notify_command = [*launcher, "--config", str(Path(config_file).expanduser().resolve()), "hook", "dsh"]
    adapter_command = [*launcher, "--config", str(target), "bridge", "dsh-adapter"]
    with state_lock(profile):
        existing = profile.read_text(encoding="utf-8") if profile.exists() else ""
        _patch_profile(existing, notify_command, adapter_command, True)
        installer._backup(profile)
        installer._backup(profile.with_name("package.json"))
        result = dsh_install.install("desktop")
        if not result["ok"]:
            return result
        current = profile.read_text(encoding="utf-8") if profile.exists() else ""
        _write(profile, _patch_profile(current, notify_command, adapter_command, True))
        if "dsh-notifyhub-native-bridge" in _dependencies(profile):
            _run([dsh_install.dsh_binary("desktop"), "plugin", "--profile", "desktop",
                  "remove", "dsh-notifyhub-native-bridge"])
    return {"ok": True, "restart_required": True, "message": "dsh 适配器已配置。请重启 dsh 桌面 App。"}


def install(config_file, options, runtime=None, dsh_home=None):
    if options.get('profile', 'desktop') != 'desktop':
        return {'ok': False, 'error': '原生续聊当前仅支持 dsh 桌面版。'}
    target = native_config_path(config_file)
    if target.name == 'gateway.json' or (target.exists() and load_config(target)['bridge'].get('gateway_enabled')):
        return {'ok': False, 'error': '当前使用独立网关，请按独立网关说明配置续聊。'}
    ids = options.get('allow_open_ids', [])
    if not isinstance(ids, list) or any(not isinstance(x, str) or not re.fullmatch(r'ou_[A-Za-z0-9]+', x) for x in ids):
        return {'ok': False, 'error': '请填写经过核实的 open_id，多个 ID 用逗号分隔。'}
    if 'dsh_enabled' in options:
        dsh_enabled = options.get('dsh_enabled') is True
        codex_enabled = options.get('codex_enabled') is True
    else:
        # Older clients sent enabled as the shared bridge switch.
        dsh_enabled = options.get('enabled') is True
        codex_enabled = dsh_enabled and options.get('codex_enabled') is True
    enabled = dsh_enabled or codex_enabled
    if enabled and not ids:
        return {'ok': False, 'error': '启用续聊前请填写允许使用者的 open_id。'}
    source_config = load_config(config_file)
    app = source_config['channels']['feishu_app']
    if not app.get('app_id') or not app.get('app_secret') or str(app['app_secret']).startswith('${'):
        return {'ok': False, 'error': '请先在 GUI 保存有效的飞书 App ID 和 App Secret。'}
    binary = dsh_install.dsh_binary('desktop')
    source = dsh_install.find_plugin()
    if not binary or not source:
        return {'ok': False, 'error': '未找到 dsh CLI 或 notifyhub 插件，请先完成环境检查。'}
    scripts = source / 'scripts'
    if not scripts.is_dir():
        scripts = source.parents[1] / 'scripts'
    runtime = Path(runtime) if runtime else runtime_path()
    home = Path(dsh_home) if dsh_home else Path(os.environ.get('DSH_HOME', '~/.dsh')).expanduser()
    profile = home / 'profiles/desktop/cordis.patch.yml'
    command = [str(_python(runtime)), str(runtime / 'scripts/notifyhub.py'), '--config', str(target), 'bridge', 'native-transport']
    try:
        with state_lock(runtime / 'installer'):
            old_patch = profile.read_text(encoding='utf-8') if profile.exists() else ''
            notify_command = [str(_python(runtime)), str(runtime / 'scripts/notifyhub.py'),
                              '--config', str(Path(config_file)), 'hook', 'dsh']
            new_patch = _patch_profile(old_patch, notify_command, command, enabled)
            backup = runtime.parent / ('native-backup-' + uuid.uuid4().hex[:12])
            backup.mkdir(parents=True, mode=0o700)
            for path, name in [(target, 'native-config.json'), (profile, 'cordis.patch.yml'), (profile.with_name('package.json'), 'package.json')]:
                if path.exists():
                    shutil.copy2(path, backup / name)
            if (runtime / 'scripts').exists():
                shutil.copytree(runtime / 'scripts', backup / 'scripts', ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
            if (runtime / 'integrations').exists():
                shutil.copytree(runtime / 'integrations', backup / 'integrations', ignore=shutil.ignore_patterns('node_modules', '__pycache__'))
            if scripts.resolve() != (runtime / 'scripts').resolve():
                shutil.copytree(scripts, runtime / 'scripts', dirs_exist_ok=True, ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
            for name in BRAND_LOGOS:
                logo = scripts.parent / 'assets' / name
                installed_logo = runtime / 'assets' / name
                if logo.is_file() and logo.resolve() != installed_logo.resolve():
                    if installed_logo.is_file():
                        previous_logo = backup / 'assets' / name
                        previous_logo.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(installed_logo, previous_logo)
                    installed_logo.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(logo, installed_logo)
            python = _python(runtime)
            if not python.is_file():
                _run([sys.executable, '-m', 'venv', str(runtime / '.venv')])
            probe = subprocess.run([str(python), '-c', 'import lark_oapi'], capture_output=True, text=True, timeout=15)
            if probe.returncode:
                _run([str(python), '-m', 'pip', 'install', 'lark-oapi>=1.8,<2'])
            deps = _dependencies(profile)
            plugin_command = [binary, 'plugin', '--profile', 'desktop']
            market_plugin = profile.parent / 'node_modules/dsh-notifyhub/lib/native-bridge.js'
            if not market_plugin.is_file() or deps.get('dsh-notifyhub', '').startswith('link:'):
                local_plugin = runtime / 'integrations/dsh'
                if source.resolve() != local_plugin.resolve():
                    shutil.copytree(source, local_plugin, dirs_exist_ok=True, ignore=shutil.ignore_patterns('node_modules', '__pycache__'))
                _run([*plugin_command, 'add', 'link:' + local_plugin.as_posix()])
            if (profile.read_text(encoding='utf-8') if profile.exists() else '') != old_patch:
                raise RuntimeError('安装期间 desktop 配置发生变化，未覆盖新配置；请刷新后重试。')
            native = load_config(str(target)) if target.exists() else source_config
            native['channels']['feishu_app'] = dict(app)
            bridge = native['bridge']
            bridge.update(enabled=enabled, allow_open_ids=list(dict.fromkeys(ids)), default_agent='dsh',
                card_actions=options.get('card_actions', bridge['card_actions']) is True,
                dsh_enabled=dsh_enabled, codex_enabled=codex_enabled)
            # Keep ledgers and session bindings untouched; neither process is restarted here.
            _write(target, json.dumps(native, ensure_ascii=False, indent=2))
            try:
                _write(profile, new_patch)
            except OSError:
                if (backup / 'native-config.json').exists():
                    shutil.copy2(backup / 'native-config.json', target)
                else:
                    target.unlink(missing_ok=True)
                raise
            message = 'NotifyHub 插件已安装。重启 dsh 后生效。' if enabled else 'NotifyHub 插件已安装，续聊暂未启用。'
            if 'dsh-notifyhub-native-bridge' in deps:
                try:
                    _run([*plugin_command, 'remove', 'dsh-notifyhub-native-bridge'])
                except (OSError, RuntimeError, subprocess.TimeoutExpired):
                    message += ' 旧续聊配置已移除，请在 dsh 插件列表卸载旧版 dsh-notifyhub-native-bridge。'
            return {'ok': True, 'mode': 'native', 'enabled': enabled, 'config_path': str(target),
                    'backup_path': str(backup), 'restart_required': True,
                    'message': message}
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
        return {'ok': False, 'error': str(error)}
