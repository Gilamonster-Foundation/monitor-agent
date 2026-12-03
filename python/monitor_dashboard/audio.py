"""Opt-in playback and push-to-talk using local programs."""

import asyncio
import os
from pathlib import Path
import shutil
import signal
import sys
import tempfile


SPEAKERS = ("auto", "say", "espeak-ng", "piper", "spd-say")
_OUTPUT_LIMIT = 24 * 1024
_PLAYBACK_TIMEOUT = 45
_TRANSCRIBE_TIMEOUT = 30


class VoiceError(RuntimeError):
    """An enabled audio feature could not complete an operation."""


def validate_voice(options):
    for key in ("enabled", "push_to_talk"):
        if not isinstance(options.get(key, False), bool):
            raise ValueError(f"dashboard.voice.{key} must be true or false")
    if options.get("speaker", "auto") not in SPEAKERS:
        raise ValueError("dashboard.voice.speaker must be auto, say, espeak-ng, piper, or spd-say")
    for key, default, minimum, maximum in (("volume", 50, 0, 100), ("capture_seconds", 5, 1, 20)):
        value = options.get(key, default)
        if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
            raise ValueError(f"dashboard.voice.{key} must be an integer from {minimum} to {maximum}")
    for key in ("speaker_voice", "piper_model"):
        if key in options and (
            not isinstance(options[key], str) or not options[key].strip() or "\x00" in options[key]
        ):
            raise ValueError(f"dashboard.voice.{key} must be a nonempty string")
    for key in ("capture_command", "transcribe_command"):
        argv = options.get(key)
        if argv is None and not options.get("push_to_talk", False):
            continue
        if (
            not isinstance(argv, list) or not argv
            or any(not isinstance(arg, str) or not arg or "\x00" in arg for arg in argv)
            or not any("{audio}" in arg for arg in argv[1:])
        ):
            raise ValueError(f"dashboard.voice.{key} must be an argument list containing {{audio}}")


class Voice:
    """Run one bounded audio action at a time.

    Capture and transcription are separate user-configured programs; each
    receives a file path in a private temporary directory. Listening returns
    editable text. The host decides whether or when to send it to chat.
    """

    def __init__(self, options):
        validate_voice(options)
        self.enabled = options.get("enabled", False)
        self.volume = options.get("volume", 50)
        self.speaker_voice = options.get("speaker_voice")
        self.piper_model = Path(options["piper_model"]).expanduser() if "piper_model" in options else None
        self.capture_seconds = options.get("capture_seconds", 5)
        self.capture_command = _command(options.get("capture_command"))
        self.transcribe_command = _command(options.get("transcribe_command"))
        self.push_to_talk = options.get("push_to_talk", False)
        self._player_name = "afplay" if sys.platform == "darwin" else "ffplay"
        self._player = shutil.which(self._player_name)
        self._engine, self._speaker = self._select(options.get("speaker", "auto"))
        self._process = None
        self._activity = None
        self._closed = False
        self._finished = asyncio.Event()
        self._finished.set()

    def _select(self, requested):
        if requested == "auto":
            candidates = ("say",) if sys.platform == "darwin" else ("piper", "espeak-ng", "spd-say")
        else:
            candidates = (requested,)
        for name in candidates:
            if name == "piper" and (self.piper_model is None or not self.piper_model.is_file() or not self._player):
                continue
            if name == "say" and self._player_name != "afplay":
                continue
            path = shutil.which(name)
            if path and (name != "say" or self._player):
                return name, path
        return None, None

    @property
    def can_speak(self):
        return self.enabled and not self._closed and self._speaker is not None

    @property
    def can_listen(self):
        return bool(self.push_to_talk and not self._closed and self.capture_command and self.transcribe_command)

    @property
    def listening(self):
        return self._activity == "listening"

    @property
    def speaking(self):
        return self._activity == "speaking"

    async def speak(self, text: str) -> bool:
        if not self.enabled or not self.volume or self._closed or self._activity or not text.strip():
            return False
        if not self.can_speak:
            raise VoiceError("No configured speech player is available")
        self._activity = "speaking"
        self._finished.clear()
        try:
            # Model text is data, even when it begins with command flags.
            phrase = text.replace("\x00", " ")[:2400]
            await self._play(phrase)
            return True
        finally:
            self._activity = None
            self._finished.set()

    async def _play(self, phrase):
        voice_args = ("-v", self.speaker_voice) if self.speaker_voice else ()
        encoded = phrase.encode()
        if self._engine == "espeak-ng":
            await self._run((self._speaker, "-a", str(self.volume), *voice_args, "--stdin"), data=encoded)
        elif self._engine == "spd-say":
            await self._run((self._speaker, "-w", "-i", str(2 * self.volume - 100), "--", phrase))
        else:
            with tempfile.TemporaryDirectory(prefix="monitor-speech-") as temporary:
                if self._engine == "say":
                    path = str(Path(temporary) / "message.aiff")
                    await self._run((self._speaker, *voice_args, "-o", path, "-f", "-"), data=encoded)
                else:
                    path = str(Path(temporary) / "message.wav")
                    await self._run((self._speaker, "-m", str(self.piper_model), "-f", path), data=encoded + b"\n")
                player = (self._player, "-v", str(self.volume / 100), path) if self._player_name == "afplay" else (
                    self._player, "-nodisp", "-autoexit", "-loglevel", "error", "-volume", str(self.volume), path
                )
                await self._run(player)

    async def listen(self) -> str:
        if not self.can_listen:
            raise VoiceError("Push-to-talk needs both configured audio commands")
        if self._activity:
            raise VoiceError("Another audio action is in progress")
        self._activity = "listening"
        self._finished.clear()
        try:
            with tempfile.TemporaryDirectory(prefix="monitor-capture-") as temporary:
                path = Path(temporary) / "clip.wav"
                capture = _substitute(self.capture_command, path, self.capture_seconds)
                await self._run(capture, timeout=self.capture_seconds + 2)
                if not path.is_file() or path.stat().st_size == 0:
                    raise VoiceError("Capture did not produce audio")
                transcriber = _substitute(self.transcribe_command, path, self.capture_seconds)
                output = await self._run(transcriber, read=True, timeout=_TRANSCRIBE_TIMEOUT)
                text = output.decode("utf-8", errors="replace").strip()
                # Return plain text, not control sequences from an external program.
                return "".join(char if char.isprintable() else " " for char in text)
        finally:
            self._activity = None
            self._finished.set()

    async def _run(self, argv, *, data=None, read=False, timeout=_PLAYBACK_TIMEOUT):
        if self._closed:
            raise VoiceError("Audio is closed")
        try:
            process = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.PIPE if data is not None else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE if read else asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as error:
            raise VoiceError(f"Could not start {Path(argv[0]).name}") from error
        self._process = process
        try:
            if self._closed:
                raise VoiceError("Audio is closed")
            if read:
                result = await asyncio.wait_for(_read_transcript(process.stdout), timeout)
                await asyncio.wait_for(process.wait(), 2)
            else:
                await asyncio.wait_for(process.communicate(data), timeout)
                result = b""
            if process.returncode:
                raise VoiceError(f"{Path(argv[0]).name} exited with status {process.returncode}")
            return result
        except TimeoutError as error:
            raise VoiceError(f"{Path(argv[0]).name} timed out") from error
        finally:
            await _stop(process)
            self._process = None

    async def close(self):
        self._closed = True
        if self._process is not None:
            _kill(self._process)
        await self._finished.wait()


def _command(argv):
    if argv and (path := shutil.which(str(Path(argv[0]).expanduser()))):
        return (path, *argv[1:])
    return ()


def _substitute(argv, audio: Path, seconds: int):
    return tuple(arg.replace("{audio}", str(audio)).replace("{seconds}", str(seconds)) for arg in argv)


async def _read_transcript(stream) -> bytes:
    try:
        await stream.readexactly(_OUTPUT_LIMIT + 1)
    except asyncio.IncompleteReadError as error:
        return error.partial
    raise VoiceError("Transcriber returned too much text")


def _kill(process):
    if process.returncode is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


async def _stop(process):
    _kill(process)
    if process.stdout is not None:
        # Drain a captured pipe after an overrun or cancellation to reap the
        # subprocess without buffering the discarded transcript.
        while await process.stdout.read(4096):
            pass
    await process.wait()
