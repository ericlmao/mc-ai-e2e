"""The run side of the camera lease (camera.py has the camera itself).

The run supervisor holds the host-wide lease while one of its players is shown by the camera: it
waits for the lease, makes sure the camera runs (cold start or unpark, after memory admission),
disconnects that player's bot, joins its own server from the camera under the player's name, and
switches the player's driver to `client`. Handing back reverses it. The lease ends with the run
(the lock is this process's file descriptor), after camera.lease_idle_seconds without a client
command, and when the camera's client restarts or the camera unit stops."""
import os
from pathlib import Path
import threading
import time

from . import camera, client, common, players, slots


class LeaseTimeout(Exception):
    """The lease stayed taken for the whole wait."""


class CameraLease:
    def __init__(self, sup):
        self.sup = sup
        self.fd = None
        self.player = None
        self.hold = False
        self.generation = None
        self.machine = camera.LeaseState()
        self.lock = threading.RLock()

    @property
    def held(self):
        return self.fd is not None

    @property
    def run_dir(self):
        return self.sup.dir

    def used_path(self):
        return self.run_dir / 'camera-used'

    def ended_path(self):
        return self.run_dir / 'camera-ended.json'

    def display(self):
        return camera.read_state().get('display') if self.held else None

    def fail(self, reason, lines=()):
        from .supervisor import RunFailed
        return RunFailed(reason, lines)

    # ---- taking the lease ----------------------------------------------------------------------
    def wait_lease(self, name, hold, wait_seconds, report, cancelled):
        """Block until the lease is ours; report the holder on every change (and every 30 s)."""
        st = self.sup.state
        info = {'run': st['run_id'], 'label': st['args'].get('label'), 'player': name,
                'port': st['ports']['server'], 'hold': hold}
        fd = camera.try_lease(info) if not camera.waiters() else None
        if fd is not None:
            return fd
        waiter = camera.register_waiter(st['run_id'], st['args'].get('label'), name)
        started, last, last_at = time.time(), None, 0
        try:
            while True:
                if slots.first_in_line(camera.waiters(), st['run_id']):
                    fd = camera.try_lease(info)
                    if fd is not None:
                        return fd
                h = camera.lease_holder()
                key = (h or {}).get('run'), (h or {}).get('player')
                if key != last or time.time() - last_at >= 30:
                    report(f'waiting for the camera: leased to {camera.describe_holder(h)}')
                    last, last_at = key, time.time()
                if cancelled():
                    raise self.fail('stopped while waiting for the camera')
                if wait_seconds is not None and time.time() - started >= wait_seconds:
                    raise LeaseTimeout(f'the camera is still leased to {camera.describe_holder(h)} after '
                                       f'{wait_seconds} s')
                time.sleep(0.5)
        finally:
            waiter.unlink(missing_ok=True)

    def wait_admission(self, reserve, what, report):
        last = None
        while True:
            admit, why = slots.admission(self.sup.config, reserve_mb=reserve)
            if admit:
                return
            if why.split(' vs ')[0][:20] != last:
                report(f'waiting for memory headroom to {what} ({why})')
                last = why.split(' vs ')[0][:20]
            if self.sup.stopping():
                raise self.fail(f'stopped while waiting for memory to {what}')
            time.sleep(2)

    def ensure_camera(self, name, report):
        """Start the camera unit when it is not running; seconds of the cold start, or None."""
        conf = self.sup.config['camera']
        state = camera.read_state()
        if camera.unit_active() and state.get('state') in ('stopping', 'stopped'):
            deadline = time.time() + 45
            while camera.unit_active() and time.time() < deadline:
                time.sleep(0.5)
        if camera.unit_active():
            if camera.read_state().get('state') == 'parked':
                self.wait_admission(int(conf['unpark_reserve_mb']), 'wake the parked camera', report)
            return None
        self.wait_admission(int(conf['reserve_mb']), 'start the camera', report)
        report(f'starting the camera (a cold start, about 50 s) as {name}')
        started = time.time()
        try:
            camera.launch_unit(self.sup.config, name)
        except Exception as e:
            raise self.fail(f'cannot start the camera unit: {e}')
        r = camera.wait_running(self.sup.config['client']['join_timeout'] + 60)
        if r is None or r.get('state') == 'failed':
            raise self.fail(f'the camera did not start ({(r or {}).get("state", "unit gone")}); see '
                            f'{camera.home() / "camera.log"}', camera.tail(camera.home() / 'camera.log'))
        return round(time.time() - started, 1)

    def on(self, name, hold=False, wait_seconds=None, report=print, cancelled=lambda: False):
        """Show player `name` through the camera; return the timings."""
        from . import setup
        ok, detail = setup.camera_compatibility(self.sup.config)
        if not ok:
            raise self.fail(detail)
        if self.held:
            if self.player == name:
                return {'already': True}
            raise self.fail(f'the camera already shows {self.player} of this run; `camera off` first')
        entry = next((p for p in players.of(self.sup.state) if p['name'] == name), None)
        if entry is None:
            raise self.fail(f'no player {name} in this run')
        t0 = time.time()
        self.machine.to('waiting')
        try:
            fd = self.wait_lease(name, hold, wait_seconds, report, lambda: cancelled() or self.sup.stopping())
        except BaseException:
            self.machine.to('free')
            raise
        timings = {'lease_wait_s': round(time.time() - t0, 1)}
        with self.lock:
            self.fd, self.player, self.hold = fd, name, hold
            self.machine.to('joining')
            self.ended_path().unlink(missing_ok=True)
            try:
                timings.update(self.hand_over(name, report))
            except BaseException as e:
                reason = getattr(e, 'reason', None) or str(e)
                self.sup.log(f'camera: handover of {name} failed ({reason}); the bot takes over again')
                self.give_back(f'handover failed: {reason}', expired=False)
                raise
            self.machine.to('held')
        timings['total_s'] = round(time.time() - t0, 1)
        self.sup.log(f'camera: {name} is on the camera {timings}')
        self.sup.save(camera={'player': name, 'hold': hold, 'since': common.now(), 'timings': timings})
        return timings

    def hand_over(self, name, report):
        timings = {}
        t = time.time()
        cold = self.ensure_camera(name, report)
        if cold is not None:
            timings['cold_start_s'] = cold
        st = self.sup.state
        r = camera.control({'op': 'prepare', 'run': st['run_id'], 'player': name,
                            'port': st['ports']['server'], 'name': name}, on_progress=report)
        if not r.get('ok'):
            raise self.fail(f'camera: {r.get("error")}')
        timings['prepare_s'] = round(time.time() - t, 1)
        for key in ('unpark_s', 'rename'):
            if r.get(key) is not None:
                timings[key] = r[key]
        if r.get('cold_s') and cold is None:
            timings['cold_start_s'] = r['cold_s']
        t = time.time()
        if any(p['name'] == name and p['driver'] == 'bot' for p in players.of(st)):
            try:
                players.call(st, [{'op': 'quit', 'player': name}], timeout=15)
            except players.PlayerError as e:
                self.sup.log(f'camera: bot {name} quit: {e}')
        timings['bot_quit_s'] = round(time.time() - t, 1)
        t = time.time()
        seen = self.join(name)
        if seen.get('name') != name or seen.get('uuid') != seen.get('offline'):
            if r.get('rename') != 'runtime':
                raise self.fail(f'the server sees {seen.get("name")} {seen.get("uuid")}, not {name} {seen.get("offline")}')
            report(f'the runtime name switch did not reach the server ({seen}); relaunching the client as {name}')
            r = camera.control({'op': 'prepare', 'run': st['run_id'], 'player': name, 'port': st['ports']['server'],
                                'name': name, 'relaunch': True}, on_progress=report)
            if not r.get('ok'):
                raise self.fail(f'camera: {r.get("error")}')
            timings['rename'], timings['cold_start_s'] = 'relaunch', r.get('cold_s')
            seen = self.join(name)
        timings['join_s'] = round(time.time() - t, 1)
        self.generation = camera.read_state().get('generation')
        self.set_driver(name, 'client')
        self.used_path().touch()
        return timings

    def join(self, name):
        """Join the run's server from the camera; wait for the world with no screen open, clear
        the join's toast, titles and chat; return the name and UUID the server gave the client."""
        from .supervisor import LogWatch, joined_pattern
        st = self.sup.state
        address = f'127.0.0.1:{st["ports"]["server"]}'
        watch = LogWatch(self.run_dir / 'server' / 'console.log')
        timeout = 60
        try:
            client.run_script(st, 'leave', {}, after=[('mc_join_server', {'address': address, 'timeoutSeconds': timeout}),
                                                      ('mc_wait_until_in_world', {'timeoutSeconds': timeout})])
            joined = joined_pattern(name)
            self.sup.wait_for(f'the join of {name} in the server log', timeout,
                              lambda: any(joined.search(line) for line in watch.lines()), ['server'])
            _, seen = client.run_script(st, 'settle', {'timeoutMs': 20000}, timeout_ms=25000)
        except client.ClientError as e:
            raise self.fail(f'camera join of {address}: {e}')
        return seen or {}

    def rejoin(self):
        """After a server restart: the camera joins the run's server again."""
        if self.held:
            self.join(self.player)
            self.used_path().touch()

    def set_driver(self, name, driver):
        self.sup.save(players=[{**p, 'driver': driver} if p['name'] == name else p for p in players.of(self.sup.state)])

    # ---- handing back ------------------------------------------------------------------------
    def give_back(self, reason, expired=True, bot=True, release=True):
        """Stop recordings and the packet capture, disconnect the camera, reconnect the bot
        (bot=False: the run is going away), switch the driver back and free the lease. Return what happened. release=False skips
        asking the camera to disconnect: its client is gone already, and the camera answers no
        control request until a new one has started (about 25 s), so the bot would wait for it."""
        with self.lock:
            if not self.held:
                return {'was': None}
            if self.machine.state in ('joining', 'held'):
                self.machine.to('returning')
            name, out = self.player, {'was': self.player, 'reason': reason}
            t = time.time()
            for key in ('clip', 'session'):
                if key in self.sup.recordings:
                    try:
                        out[f'{key}_recording'] = self.sup.stop_recording(key)
                    except Exception as e:  # RunFailed: ffmpeg wrote nothing
                        self.sup.log(f'camera: recording {key}: {getattr(e, "reason", e)}')
            if self.sup.capture:
                try:
                    out['packets'] = self.sup.stop_capture()
                except Exception as e:  # an unwritable evidence dir
                    self.sup.log(f'camera: packet capture: {getattr(e, "reason", e)}')
            r = camera.control({'op': 'release', 'run': self.sup.state['run_id']}, timeout=60) \
                if release and camera.control_path().exists() else {'ok': True}
            if not r.get('ok'):
                self.sup.log(f'camera: release: {r.get("error")}')
            if bot and self.sup.state.get('pids', {}).get('server') and common.pid_alive(self.sup.state['pids']['server']):
                try:
                    v = self.sup.spawn_bot(name)
                    out['bot_join_ms'] = v.get('spawnMs')
                except Exception as e:
                    self.sup.log(f'camera: bot {name} could not rejoin: {getattr(e, "reason", e)}')
                    out['bot_error'] = getattr(e, 'reason', str(e))
            self.set_driver(name, 'bot')
            os.close(self.fd)
            self.fd, self.player, self.generation = None, None, None
            self.machine.to('free')
            out['handback_s'] = round(time.time() - t, 1)
            if expired:
                common.write_json(self.ended_path(), {'player': name, 'reason': reason, 'at': common.now()})
            self.sup.log(f'camera: {name} handed back to its bot ({reason}) {out}')
            self.sup.save(camera=None, camera_last={'player': name, 'reason': reason, 'at': common.now()})
            return out

    def check(self):
        """From the watch loop: end a lease whose holder went idle or whose camera went away."""
        if not self.held or self.machine.state != 'held':
            return
        if not self.lock.acquire(blocking=False):
            return
        try:
            if not self.held or self.machine.state != 'held':
                return
            conf = self.sup.config['camera']
            st = camera.read_state()
            try:
                used = self.used_path().stat().st_mtime
            except OSError:
                used = time.time()
            reason, release = None, True
            if not camera.unit_active():
                reason, release = 'the camera stopped', False
            elif st.get('generation') != self.generation or st.get('state') == 'starting':
                reason, release = 'the camera client restarted', False
            elif (st.get('lease') or {}).get('run') != self.sup.state['run_id']:
                reason = 'the camera no longer serves this run'
            elif camera.lease_idle_expired(used, time.time(), int(conf['lease_idle_seconds']), self.hold):
                reason = f'no client command for {conf["lease_idle_seconds"]} s'
            if reason:
                self.give_back(reason, release=release)
        finally:
            self.lock.release()


def expired_hint(run_dir):
    """Why this run's last lease ended on its own, or None."""
    info = common.read_json(Path(run_dir) / 'camera-ended.json')
    return info
