"""Exercise the opt-in capture path without sound hardware."""

import asyncio
from pathlib import Path
import sys
import tempfile
import unittest

from monitor_dashboard.audio import Voice, VoiceError


class AudioTest(unittest.IsolatedAsyncioTestCase):
    async def test_explicit_capture_and_cancel_are_bounded(self):
        with tempfile.TemporaryDirectory() as temporary:
            marker = Path(temporary) / "captured"
            capture = [
                sys.executable, "-c",
                "from pathlib import Path; import sys; "
                "Path(sys.argv[1]).write_text('audio'); Path(sys.argv[2]).touch()",
                "{audio}", str(marker),
            ]
            transcriber = [
                sys.executable, "-c",
                "from pathlib import Path; import sys; "
                "print('Text for review' if Path(sys.argv[1]).read_text() == 'audio' else '')",
                "{audio}",
            ]
            options = {"capture_command": capture, "transcribe_command": transcriber}
            disabled = Voice(options)
            self.assertFalse(await disabled.speak("hello"))
            with self.assertRaisesRegex(VoiceError, "Push-to-talk"):
                await disabled.listen()
            self.assertFalse(marker.exists())

            options["push_to_talk"] = True
            voice = Voice(options)
            self.assertTrue(voice.can_listen)
            self.assertEqual(await voice.listen(), "Text for review")
            self.assertTrue(marker.exists())
            await voice.close()

            options["capture_command"] = [
                sys.executable, "-c", "import time; time.sleep(30)", "{audio}",
            ]
            slow = Voice(options)
            task = asyncio.create_task(slow.listen())
            await asyncio.sleep(0.03)
            self.assertTrue(slow.listening)
            await asyncio.wait_for(slow.close(), 2)
            with self.assertRaises(VoiceError):
                await task
            self.assertFalse(slow.listening)


if __name__ == "__main__":
    unittest.main()
