"""Synthetic producer for the Android/JVM protocol test. Loopback only.

The one-use QR is sent directly through the private child-process pipe.
Do not persist it to disk or route it to build logs.
"""
from __future__ import annotations

import base64
import io
from pathlib import Path
import sys
import tempfile
import threading
from unittest.mock import patch
import wave

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import segno

from music_vault.core.runtime_policy import RuntimePolicy
from music_vault.phone import transport
from music_vault.phone.manifest import prepare
from music_vault.phone.selection import Playlist, Selection, Song


def main() -> None:
    if sys.stdout.isatty() or sys.argv[1:] != ["--synthetic-pipe"]:
        raise SystemExit("Run from the Android interoperability test.")
    with tempfile.TemporaryDirectory(prefix="mv-interop-") as folder:
        root = Path(folder).resolve()
        covers = root / "covers"
        covers.mkdir()
        image = covers / "print.png"
        segno.make_qr("Artwork test").save(str(image), kind="png", scale=3)
        songs = {}
        for number in (1, 2):
            filename = root / f"silent {number}.wav"
            with wave.open(str(filename), "wb") as stream:
                stream.setparams((1, 2, 16000, 0, "NONE", ""))
                stream.writeframes(bytes(number * 320000))
            songs[number] = Song(number, "Synthetic " + str(number), "Study", "Ω", 10000 * number, filename, image)
        selection = Selection((
            (Playlist(False, 9, "Morning", 1), (1,)),
            (Playlist(True, 5, "Evening · 日", 2), (2, 1)),
        ), songs)
        share = prepare(selection, root)
        session = transport.Session(share, transport.Interface("127.0.0.1", 32), RuntimePolicy())
        completed = False
        # No real interface, phone or public network. Produce a LAN-format
        # invitation for the test client, whose socket always dials loopback.
        test_ip = "192.168.251.201"

        def event(name, value):
            nonlocal completed
            if name == "ready":
                invite = value[0].replace("mv1:127.0.0.1:", "mv1:" + test_ip + ":")
                code = segno.make_qr(invite, error="m")
                pix = bytes(0 if bit else 255 for row in code.matrix_iter(scale=5, border=4) for bit in row)
                print(base64.b64encode(pix).decode("ascii"), flush=True)
            elif name == "complete":
                completed = True

        timeout = threading.Timer(80, session.stop)
        timeout.start()
        create = transport._certificate
        try:
            with patch.object(transport, "_certificate", lambda address: create(test_ip)):
                session.run(event)
        finally:
            timeout.cancel()
            session.stop()
        if not completed or (root / "android_library_id.txt").stat().st_size != 32:
            raise SystemExit("No positive receipt.")


if __name__ == "__main__":
    main()
