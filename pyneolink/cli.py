from __future__ import annotations

import argparse
from collections.abc import Callable
import json
from pathlib import Path
import sys
import time
import traceback
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pyneolink.push import PushEvent

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from pyneolink.camera import Camera
    from pyneolink.config import CameraConfig, load_config, write_json_config
    from pyneolink.core.const import msg
    from pyneolink.core.discovery import local_discover, remote_uid_lookup
    from pyneolink.stream_server import serve_streams
else:
    from .camera import Camera
    from .config import CameraConfig, load_config, write_json_config
    from .core.const import msg
    from .core.discovery import local_discover, remote_uid_lookup
    from .stream_server import serve_streams


CommandHandler = Callable[[argparse.Namespace], int]
CameraCommandHandler = Callable[[argparse.Namespace, Camera, CameraConfig], int]


def _parse_preset_selector(value: str) -> int | str:
    try:
        return int(value)
    except ValueError:
        return value


def _parse_channel_id(value: str) -> int:
    """Reject an invalid channel while parsing, before the command wakes up a camera."""
    if value.isdecimal() and int(value) <= 255:
        return int(value)
    raise argparse.ArgumentTypeError(msg.Error.ChannelIdValue)


def _print_push_event(event: PushEvent, *, json_output: bool, full_response: bool) -> None:
    """Print the same event representation for read and watch, flushing each line.

    JSON mode uses one object per line (JSONL). Text mode prefers server time
    and folds title whitespace so one notification occupies one console line.
    """
    if json_output or full_response:
        print(json.dumps(event.info(full_response=full_response), ensure_ascii=False), flush=True)
        return
    title = f" | {' '.join(event.title.split())}" if event.title else ""
    print(
        f"{event.server_time_raw or event.received_at} "
        f"{event.event_type or 'UNKNOWN'} {event.camera_uid or '-'}{title}",
        flush=True,
    )


class CLI:
    """Command-line interface wrapper around the public SDK."""

    def __init__(self, argv: list[str] | None = None) -> None:
        """
        Create a CLI runner.

        :param argv: Optional argument list. Defaults to ``sys.argv[1:]`` when parsed by argparse.
        """
        self.argv = argv
        self.parser = self.build_parser()
        self.handlers: dict[str, CommandHandler] = {
            "convert-config": self.run_convert_config,
            "serve": self.run_serve,
            "discover": self.run_discover,
            "status": self.run_camera_command,
            "info": self.run_camera_command,
            "uid": self.run_camera_command,
            "battery": self.run_camera_command,
            "reboot": self.run_camera_command,
            "led": self.run_camera_command,
            "snapshot": self.run_camera_command,
            "record": self.run_camera_command,
            "events": self.run_camera_command,
            "motion": self.run_camera_command,
            "voice": self.run_camera_command,
            "pir": self.run_camera_command,
            "ir": self.run_camera_command,
            "ptz": self.run_camera_command,
            "push": self.run_push,
        }
        self.camera_handlers: dict[str, CameraCommandHandler] = {
            "status": self.camera_status,
            "info": self.camera_info,
            "uid": self.camera_uid,
            "battery": self.camera_battery,
            "reboot": self.camera_reboot,
            "led": self.camera_led,
            "snapshot": self.camera_snapshot,
            "record": self.camera_record,
            "events": self.camera_events,
            "motion": self.camera_motion,
            "voice": self.camera_voice,
            "pir": self.camera_pir,
            "ir": self.camera_ir,
            "ptz": self.camera_ptz,
        }

    def run(self) -> int:
        """Parse arguments and run the selected command."""
        args = self.parse_args(self.argv)
        if not args.command:
            self.parser.print_help()
            return 1

        handler = self.handlers.get(args.command)
        if handler is None:
            self.parser.error(msg.Error.UnknownCommand.format(command=args.command))

        try:
            return handler(args)
        except KeyboardInterrupt:
            print(msg.Log.Stopped)
            return 0
        except Exception as exc:
            print(msg.Log.Error.format(exc=exc), file=sys.stderr)
            if getattr(args, "debug", False):
                traceback.print_exc()
            return 2

    def parse_args(self, argv: list[str] | None = None) -> argparse.Namespace:
        """
        Parse command-line arguments.

        :param argv: Optional argument list to parse.
        """
        args = self.parser.parse_args(argv)
        if args.info:
            if args.command:
                print(msg.Log.InfoFlagIgnored.format(command=args.command), file=sys.stderr)
            else:
                args.command = "info"
        return args

    def build_parser(self) -> argparse.ArgumentParser:
        """Build and return the argparse command tree."""
        parser = argparse.ArgumentParser(prog="pyneolink")
        parser.add_argument("--config", default="config.json")
        parser.add_argument("--state", default=str(Path.home() / "pyneolink"))
        self.add_storage_option(parser, default=Path.home() / "pyneolink")
        parser.add_argument("--debug", action="store_true")
        parser.add_argument("--camera")
        parser.add_argument(
            "--info", action="store_true", help="Connect to the camera and print camera information as JSON"
        )
        subparsers = parser.add_subparsers(dest="command")

        push = subparsers.add_parser("push", help="Cloud push subscriptions and camera-independent reception")
        self.add_common_options(push)
        self.add_camera_option(push)
        push_actions = push.add_subparsers(dest="push_action", required=True)
        for action in ("init", "subscribe", "status", "unsubscribe", "watch", "read"):
            command = push_actions.add_parser(action)
            self.add_common_options(command)
            self.add_camera_option(command)
            command.add_argument("--database", type=Path, help="Override the camera SQLite path")
            command.add_argument("--legacy-state-dir", "--push-state-dir", type=Path, dest="legacy_state_dir")
            command.add_argument("--json", action="store_true", help="Print structured results/events")
            if action == "init":
                source = command.add_mutually_exclusive_group()
                source.add_argument("--firebase-config", type=Path)
                source.add_argument("--android-strings", type=Path)
            if action == "unsubscribe":
                command.add_argument("--verify", action=argparse.BooleanOptionalAction, default=True)
                command.add_argument("--retry-rejected", action="store_true")
            if action in ("watch", "read"):
                command.add_argument(
                    "--full-response", action="store_true", help="Include private decrypted response in JSON output"
                )
                command.add_argument(
                    "--raw-output",
                    type=Path,
                    help="Append full decrypted push messages to .jsonl (sensitive; testing only)",
                )
            if action == "watch":
                command.add_argument("--duration", type=float, help="Seconds to listen; default: until Ctrl+C")
                command.add_argument("--skip-previous", action=argparse.BooleanOptionalAction, default=True)
                command.add_argument(
                    "--reconnect-delay", type=float, default=30, help="Initial retry delay in seconds (1-300)"
                )
            if action == "read":
                command.add_argument("--sync", action=argparse.BooleanOptionalAction, default=True)
                command.add_argument("--sync-timeout", type=float, default=10, help="Maximum catch-up time in seconds")
                command.add_argument(
                    "--idle-timeout", type=float, default=2, help="Finish catch-up after this idle period"
                )
                command.add_argument("--limit", type=int, default=1000, help="Maximum unread events to return")

        for name in ("status", "info", "uid", "reboot"):
            command_parser = subparsers.add_parser(name)
            self.add_common_options(command_parser)
            self.add_camera_option(command_parser)

        battery = subparsers.add_parser("battery")
        self.add_common_options(battery)
        self.add_camera_option(battery)
        battery.add_argument("--raw", action="store_true", help="Print raw battery XML")
        battery.add_argument("--watch", action="store_true", help="Repeat the battery request")
        battery.add_argument("--interval", type=float, default=60.0, help="Seconds between repeated battery requests")
        battery.add_argument("--count", type=int, help="Number of battery requests before exiting")
        battery.add_argument("--mode", choices=["reconnect", "online"], default="reconnect")

        led = subparsers.add_parser("led")
        self.add_common_options(led)
        self.add_camera_option(led)
        led.add_argument("value", nargs="?", choices=["on", "off", "auto"])

        snapshot = subparsers.add_parser("snapshot")
        self.add_common_options(snapshot)
        self.add_camera_option(snapshot)
        snapshot.add_argument("-out", "--out", required=True, help="Path or directory for the JPEG snapshot")
        snapshot.add_argument(
            "--quality", default="high", choices=["high", "low"], help="Main-stream or smaller sub-stream picture"
        )
        snapshot.add_argument(
            "--channel-id",
            type=_parse_channel_id,
            help="Camera channel, such as a second lens; default: channel from the config",
        )

        record = subparsers.add_parser("record")
        self.add_common_options(record)
        self.add_camera_option(record)
        record.add_argument("-out", "--out", required=True, help="Path or directory for the MPEG-TS recording")
        record.add_argument("--duration", type=float, help="Seconds to record; omit to record until Ctrl+C")
        record.add_argument("--quality", default="high", choices=["high", "low"])

        events = subparsers.add_parser("events")
        self.add_common_options(events)
        self.add_camera_option(events)
        events.add_argument("--count", type=int, help="Stop after N events; omit to keep listening")

        motion = subparsers.add_parser("motion")
        self.add_common_options(motion)
        self.add_camera_option(motion)
        motion.add_argument("--watch", action="store_true", help="Keep listening for motion events")
        motion.add_argument("--count", type=int, help="With --watch, stop after N events")
        motion.add_argument("--duration", type=float, help="With --watch, stop after this many seconds")
        motion.add_argument(
            "--timeout", type=float, default=3.0, help="Seconds to wait for an immediate motion state event"
        )

        voice = subparsers.add_parser("voice")
        self.add_common_options(voice)
        self.add_camera_option(voice)
        voice.add_argument("--file", help="Audio file to play through the camera speaker")
        voice.add_argument("--microphone", action="store_true", help="Use the local microphone as the voice source")
        voice.add_argument("--tone", type=float, help="Play a generated test tone at this frequency, for example 1000")
        voice.add_argument("--siren", action="store_true", help="Trigger the camera siren")
        voice.add_argument("--seconds", type=float, help="Seconds for microphone or tone modes")
        voice.add_argument("--volume", type=float, default=1.0)
        voice.add_argument(
            "--voice-codec", choices=["python", "ffmpeg"], default="python", help="ADPCM encoder for --file"
        )
        voice.add_argument("--voice-wait-ack", action="store_true", help="Wait for every talk packet acknowledgement")

        pir = subparsers.add_parser("pir")
        self.add_common_options(pir)
        self.add_camera_option(pir)
        pir.add_argument("action", choices=["status", "on", "off"])

        ir = subparsers.add_parser("ir")
        self.add_common_options(ir)
        self.add_camera_option(ir)
        ir.add_argument("action", choices=["status", "on", "off", "auto"])

        ptz = subparsers.add_parser("ptz")
        self.add_common_options(ptz)
        self.add_camera_option(ptz)
        ptz.add_argument("action", choices=["presets", "preset"])
        ptz.add_argument("preset_id", nargs="?", type=_parse_preset_selector)

        discover = subparsers.add_parser("discover")
        self.add_common_options(discover)
        discover.add_argument("--uid")
        discover.add_argument("--timeout", type=float, default=5.0)
        discover.add_argument("--remote", action="store_true")

        serve = subparsers.add_parser("serve")
        self.add_common_options(serve)
        serve.add_argument("--host")
        serve.add_argument("--port", type=int)
        serve.add_argument("--buffer-seconds", type=float, default=1.0)
        serve.add_argument("--hls-buffer-mb", type=int, default=100)
        serve.add_argument("--hls-segment-seconds", type=float, default=2.0)

        convert = subparsers.add_parser("convert-config")
        self.add_common_options(convert)
        convert.add_argument("--from", dest="source", default="config.toml")
        convert.add_argument("--to", dest="target", default="config.json")

        return parser

    @staticmethod
    def add_common_options(parser: argparse.ArgumentParser) -> None:
        """
        Add global options to a subcommand parser.

        :param parser: Subcommand parser to update.
        """
        parser.add_argument("--config", default=argparse.SUPPRESS)
        parser.add_argument("--state", default=argparse.SUPPRESS)
        CLI.add_storage_option(parser)
        parser.add_argument("--debug", action="store_true", default=argparse.SUPPRESS)

    @staticmethod
    def add_storage_option(parser: argparse.ArgumentParser, *, default: object = argparse.SUPPRESS) -> None:
        """Expose the shared SQLite directory without overriding parent options."""
        parser.add_argument(
            "--storage-dir",
            "--storage_dir",
            type=Path,
            default=default,
            help="Shared SQLite state directory (default: ~/pyneolink); relative to the working directory",
        )

    @staticmethod
    def add_camera_option(parser: argparse.ArgumentParser) -> None:
        """
        Add camera selection without overwriting the global ``--camera`` default.

        :param parser: Subcommand parser to update.
        """
        parser.add_argument("--camera", default=argparse.SUPPRESS)

    def run_convert_config(self, args: argparse.Namespace) -> int:
        """
        Convert a TOML or JSON config file to JSON.

        :param args: Parsed CLI arguments.
        """
        cfg = load_config(args.source)
        write_json_config(cfg, args.target)
        print(msg.Log.ConfigWritten.format(path=args.target))
        return 0

    def run_serve(self, args: argparse.Namespace) -> int:
        """
        Start the HTTP stream server.

        :param args: Parsed CLI arguments.
        """
        serve_streams(
            args.config,
            host=args.host,
            port=args.port,
            state_path=getattr(args, "state", str(Path.home() / "pyneolink")),
            storage_dir=args.storage_dir,
            debug=getattr(args, "debug", False),
            buffer_seconds=args.buffer_seconds,
            hls_buffer_mb=args.hls_buffer_mb,
            hls_segment_seconds=args.hls_segment_seconds,
        )
        return 0

    def run_discover(self, args: argparse.Namespace) -> int:
        """
        Discover camera addresses locally or through UID lookup.

        :param args: Parsed CLI arguments.
        """
        hits = local_discover(args.uid, timeout=args.timeout)
        if args.uid is not None and (args.remote or not hits):
            hits.extend(remote_uid_lookup(args.uid, timeout=args.timeout))
        if not hits:
            print(msg.Log.NoUidAddresses)
            return 1
        for hit in hits:
            uid = f" uid={hit.uid}" if hit.uid else ""
            print(msg.Log.DiscoveryHit.format(host=hit.address[0], port=hit.address[1], uid=uid, source=hit.source))
        return 0

    def run_push(self, args: argparse.Namespace) -> int:
        """Run cloud operations without opening the CLI's normal camera context."""
        from pyneolink.push import PushClient

        def diagnostic(record: dict) -> None:
            if args.debug:
                print(json.dumps(record, ensure_ascii=False), file=sys.stderr, flush=True)
            elif record.get("status") == "reconnecting":
                print(f"Push disconnected; retry in {record['delay']:g}s.", file=sys.stderr, flush=True)

        camera_config = None
        if args.push_action in ("subscribe", "status", "unsubscribe"):
            camera_config = load_config(args.config).camera(args.camera)
        client = PushClient(
            camera_config,
            camera_name=args.camera,
            storage_dir=args.storage_dir,
            database=args.database,
            legacy_state_dir=args.legacy_state_dir,
            diagnostic_callback=diagnostic,
        )
        if args.push_action in ("watch", "read") and args.raw_output is not None:
            print("Raw push capture enabled: the file may contain private text and URLs.", file=sys.stderr)
        if args.push_action == "read":
            events = client.read(
                sync=args.sync,
                sync_timeout=args.sync_timeout,
                idle_timeout=args.idle_timeout,
                limit=args.limit,
                raw_output=args.raw_output,
            )
            for event in events:
                _print_push_event(event, json_output=args.json, full_response=args.full_response)
            if not (args.json or args.full_response):
                print(f"Read {len(events)} unread push event(s).", file=sys.stderr)
            return 0
        if args.push_action == "watch":
            if not (args.json or args.full_response):
                print("Listening for push events. Ctrl+C to stop.", file=sys.stderr, flush=True)
            with client.watch(
                skip_previous=args.skip_previous,
                duration=args.duration,
                reconnect_delay=args.reconnect_delay,
                raw_output=args.raw_output,
            ) as events:
                for event in events:
                    _print_push_event(event, json_output=args.json, full_response=args.full_response)
            if not (args.json or args.full_response):
                print("Push watch finished.", file=sys.stderr)
            return 0
        if args.push_action == "init":
            firebase = None
            if args.firebase_config is not None:
                firebase = json.loads(args.firebase_config.read_text(encoding="utf-8"))
            result = client.initialize(firebase, android_strings=args.android_strings)
        elif args.push_action == "unsubscribe":
            result = client.unsubscribe(verify=args.verify, retry_rejected=args.retry_rejected)
        else:
            result = getattr(client, args.push_action)()
        if args.json:
            print(json.dumps(result.info(), ensure_ascii=False))
        else:
            messages = {
                "receiver-ready": "Push receiver ready.",
                "subscribed": "Subscribed.",
                "already-subscribed": "Already subscribed (verified).",
                "subscription-accepted": "Subscription accepted.",
                "subscribed-after-timeout": "Subscribed (verified after timeout).",
                "unsubscribed": "Unsubscribed (verified).",
                "removal-accepted": "Removal accepted; not yet verified.",
                "verification-unavailable": "Could not verify subscription; no create request sent.",
                "creation-unconfirmed": "Creation result is unknown; no automatic retry.",
                "subscription-rejected": "Subscription rejected by the camera.",
            }
            if result.details.get("protocol") == "legacy":
                messages.update(
                    {
                        "subscription-accepted": "Subscription accepted (legacy registration; no status or removal).",
                        "unknown": "Legacy registration: its current state cannot be queried.",
                        "unsupported": "Legacy registration: no removal command is known; nothing was sent.",
                    }
                )
            print(messages.get(result.status, f"Push: {result.status}."))
        if args.debug:
            diagnostic(result.info())
        return 0 if result.ok else 1

    def run_camera_command(self, args: argparse.Namespace) -> int:
        """
        Load camera configuration, open a camera connection, and dispatch a camera command.

        :param args: Parsed CLI arguments.
        """
        cfg = load_config(args.config)
        cam_cfg = cfg.camera(getattr(args, "camera", None))
        handler = self.camera_handlers[args.command]

        with Camera(
            cam_cfg, state_path=args.state, storage_dir=args.storage_dir, debug=getattr(args, "debug", False)
        ) as cam:
            return handler(args, cam, cam_cfg)

    def camera_status(self, args: argparse.Namespace, cam: Camera, cam_cfg: CameraConfig) -> int:
        """
        Print a simple connected status.

        :param args: Parsed CLI arguments.
        :param cam: Connected camera instance.
        :param cam_cfg: Selected camera configuration.
        """
        print(msg.Log.CameraConnected.format(name=cam_cfg.name))
        return 0

    def camera_info(self, args: argparse.Namespace, cam: Camera, cam_cfg: CameraConfig) -> int:
        """
        Print camera information as JSON.

        :param args: Parsed CLI arguments.
        :param cam: Connected camera instance.
        :param cam_cfg: Selected camera configuration.
        """
        print(json.dumps(cam.info(include_sensitive=getattr(args, "debug", False)), indent=2, ensure_ascii=False))
        return 0

    def camera_uid(self, args: argparse.Namespace, cam: Camera, cam_cfg: CameraConfig) -> int:
        """
        Print the camera UID.

        :param args: Parsed CLI arguments.
        :param cam: Connected camera instance.
        :param cam_cfg: Selected camera configuration.
        """
        print(cam.get_uid() or "")
        return 0

    def camera_battery(self, args: argparse.Namespace, cam: Camera, cam_cfg: CameraConfig) -> int:
        """
        Dispatch battery commands.

        :param args: Parsed CLI arguments.
        :param cam: Connected camera instance.
        :param cam_cfg: Selected camera configuration.
        """
        battery_handlers: list[tuple[bool, Callable[[], int]]] = [
            (args.raw, lambda: self.camera_battery_raw(args, cam)),
            (args.watch, lambda: self.camera_battery_watch(args, cam)),
        ]
        for enabled, handler in battery_handlers:
            if enabled:
                return handler()
        return self.camera_battery_once(args, cam)

    def camera_battery_raw(self, args: argparse.Namespace, cam: Camera) -> int:
        """
        Print raw battery XML.

        :param args: Parsed CLI arguments.
        :param cam: Connected camera instance.
        """
        print(cam.battery().raw(mode=args.mode) or "")
        return 0

    def camera_battery_once(self, args: argparse.Namespace, cam: Camera) -> int:
        """
        Print one parsed battery response.

        :param args: Parsed CLI arguments.
        :param cam: Connected camera instance.
        """
        print(json.dumps(cam.battery().info(mode=args.mode), indent=2, ensure_ascii=False))
        return 0

    def camera_battery_watch(self, args: argparse.Namespace, cam: Camera) -> int:
        """
        Print repeated battery responses.

        :param args: Parsed CLI arguments.
        :param cam: Connected camera instance.
        """
        with cam.battery().info(interval=args.interval, count=args.count, mode=args.mode) as updates:
            for item in updates:
                print(json.dumps(item, indent=2, ensure_ascii=False), flush=True)
        return 0

    def camera_reboot(self, args: argparse.Namespace, cam: Camera, cam_cfg: CameraConfig) -> int:
        """
        Send a reboot request.

        :param args: Parsed CLI arguments.
        :param cam: Connected camera instance.
        :param cam_cfg: Selected camera configuration.
        """
        cam.reboot()
        print(msg.Log.RebootSent.format(name=cam_cfg.name))
        return 0

    def camera_led(self, args: argparse.Namespace, cam: Camera, cam_cfg: CameraConfig) -> int:
        """
        Get or set the camera LED state.

        :param args: Parsed CLI arguments.
        :param cam: Connected camera instance.
        :param cam_cfg: Selected camera configuration.
        """
        print(json.dumps(cam.led(args.value), indent=2, ensure_ascii=False))
        return 0

    def camera_snapshot(self, args: argparse.Namespace, cam: Camera, cam_cfg: CameraConfig) -> int:
        """
        Save a JPEG snapshot.

        :param args: Parsed CLI arguments.
        :param cam: Connected camera instance.
        :param cam_cfg: Selected camera configuration.
        """
        path = cam.snapshot(out=args.out, quality=args.quality, channel_id=args.channel_id)
        print(msg.Log.SnapshotSaved.format(output=path))
        return 0

    def camera_record(self, args: argparse.Namespace, cam: Camera, cam_cfg: CameraConfig) -> int:
        """
        Record a camera stream to a local file.

        :param args: Parsed CLI arguments.
        :param cam: Connected camera instance.
        :param cam_cfg: Selected camera configuration.
        """
        stream = "mainStream" if args.quality == "high" else "subStream"
        if args.duration is not None:
            path = cam.record(out=args.out, duration=args.duration, stream=stream)
            print(msg.Log.RecordingSaved.format(output=path))
            return 0

        recorder = cam.record(out=args.out, stream=stream)
        print(msg.Log.RecordingStarted.format(output=recorder.path), flush=True)
        try:
            while recorder.running:
                time.sleep(0.25)
        finally:
            path = recorder.stop()
            print(msg.Log.RecordingSaved.format(output=path))
        return 0

    def camera_events(self, args: argparse.Namespace, cam: Camera, cam_cfg: CameraConfig) -> int:
        """
        Listen for motion events through the legacy events command.

        :param args: Parsed CLI arguments.
        :param cam: Connected camera instance.
        :param cam_cfg: Selected camera configuration.
        """
        return self.camera_motion_watch(args, cam)

    def camera_motion(self, args: argparse.Namespace, cam: Camera, cam_cfg: CameraConfig) -> int:
        """
        Read current motion status or watch motion events.

        :param args: Parsed CLI arguments.
        :param cam: Connected camera instance.
        :param cam_cfg: Selected camera configuration.
        """
        if args.watch:
            return self.camera_motion_watch(args, cam)
        print(json.dumps(cam.motion().status(timeout=args.timeout), indent=2, ensure_ascii=False))
        return 0

    def camera_motion_watch(self, args: argparse.Namespace, cam: Camera) -> int:
        """
        Print motion events until the watch condition is met.

        :param args: Parsed CLI arguments.
        :param cam: Connected camera instance.
        """
        printed = 0
        with cam.motion().watch(duration=getattr(args, "duration", None)) as events:
            for event in events:
                print(
                    msg.Log.EventReceived.format(
                        time=event.received_at.strftime("%H:%M:%S"),
                        event=event,
                    ),
                    flush=True,
                )
                printed += 1
                if args.count and printed >= args.count:
                    return 0
        return 0

    def camera_voice(self, args: argparse.Namespace, cam: Camera, cam_cfg: CameraConfig) -> int:
        """
        Send voice, tone, microphone audio, or siren command.

        :param args: Parsed CLI arguments.
        :param cam: Connected camera instance.
        :param cam_cfg: Selected camera configuration.
        """
        enabled_sources = sum(
            1 for enabled in (args.file, args.microphone, args.tone is not None, args.siren) if enabled
        )
        if enabled_sources > 1:
            self.parser.error("Use only one of --file, --microphone, --tone, or --siren")
        if enabled_sources == 0:
            self.parser.error(msg.Error.VoiceNoInput)

        with cam.voice() as voice:
            if args.siren:
                voice.siren()
                print(msg.Log.SirenSent)
                return 0
            if args.file:
                voice.play(
                    args.file,
                    volume=args.volume,
                    codec=args.voice_codec,
                    wait_ack=args.voice_wait_ack,
                    on_ready=lambda _config: print(msg.Log.VoicePlaying.format(input=args.file), flush=True),
                )
            elif args.microphone:
                voice.microphone(
                    volume=args.volume,
                    seconds=args.seconds,
                    wait_ack=args.voice_wait_ack,
                    on_ready=lambda _config: print(msg.Log.VoiceReady, flush=True),
                )
            else:
                voice.tone(
                    frequency=args.tone,
                    seconds=args.seconds or 3.0,
                    volume=args.volume,
                    wait_ack=args.voice_wait_ack,
                    on_ready=lambda _config: print(
                        msg.Log.VoicePlaying.format(input=f"{args.tone:g} Hz tone"), flush=True
                    ),
                )
        print(msg.Log.VoiceSent)
        return 0

    def camera_pir(self, args: argparse.Namespace, cam: Camera, cam_cfg: CameraConfig) -> int:
        """
        Get or set PIR status.

        :param args: Parsed CLI arguments.
        :param cam: Connected camera instance.
        :param cam_cfg: Selected camera configuration.
        """
        pir = cam.settings().pir
        actions: dict[str, Callable[[], dict]] = {
            "status": pir.status,
            "on": pir.on,
            "off": pir.off,
        }
        print(json.dumps(actions[args.action](), indent=2, ensure_ascii=False))
        return 0

    def camera_ir(self, args: argparse.Namespace, cam: Camera, cam_cfg: CameraConfig) -> int:
        """
        Get or set IR light mode.

        :param args: Parsed CLI arguments.
        :param cam: Connected camera instance.
        :param cam_cfg: Selected camera configuration.
        """
        ir = cam.settings().ir
        actions: dict[str, Callable[[], dict]] = {
            "status": ir.status,
            "on": ir.on,
            "off": ir.off,
            "auto": ir.auto,
        }
        print(json.dumps(actions[args.action](), indent=2, ensure_ascii=False))
        return 0

    def camera_ptz(self, args: argparse.Namespace, cam: Camera, cam_cfg: CameraConfig) -> int:
        """List or recall stored PTZ presets."""
        ptz = cam.ptz()
        if args.action == "presets":
            if args.preset_id is not None:
                self.parser.error("PTZ preset selector is only valid with 'ptz preset'")
            presets = ptz.presets()
            print(
                json.dumps(
                    [{"id": preset.id, "name": preset.name, "enabled": preset.enabled} for preset in presets],
                    indent=2,
                    ensure_ascii=False,
                )
            )
            return 0
        if args.preset_id is None:
            self.parser.error("PTZ preset ID or name is required: pyneolink ptz preset <id-or-name>")
        ptz.goto_preset(args.preset_id)
        print(msg.Log.PtzPresetRecalled.format(preset_id=args.preset_id))
        return 0


def main(argv: list[str] | None = None) -> int:
    """Run the CLI with explicit arguments or the process command line."""
    return CLI(argv).run()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
