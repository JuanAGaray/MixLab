"""Convierte audio a nota de voz OGG Opus mono a 16 kHz."""

import os
import shutil
import subprocess
import tempfile

from .gowa_send import inspect_ogg_opus


class VoiceNoteError(Exception):
    pass


def _ffmpeg():
    found = shutil.which('ffmpeg')
    if found:
        return found
    try:
        import imageio_ffmpeg
    except ImportError as exc:
        raise VoiceNoteError('Falta ffmpeg para convertir la nota de voz.') from exc
    return imageio_ffmpeg.get_ffmpeg_exe()


def convert_to_voice_note(audio_bytes, suffix='.mp3'):
    """Devuelve bytes OGG Opus mono 16 kHz listos para send_audio."""
    if not audio_bytes:
        raise VoiceNoteError('El audio generado está vacío.')
    ffmpeg = _ffmpeg()
    source = tempfile.NamedTemporaryFile(suffix=suffix or '.mp3', delete=False)
    target = tempfile.NamedTemporaryFile(suffix='.ogg', delete=False)
    source_path = source.name
    target_path = target.name
    try:
        source.write(audio_bytes)
        source.close()
        target.close()
        command = [
            ffmpeg, '-y', '-i', source_path,
            '-ac', '1', '-ar', '16000',
            '-c:a', 'libopus', '-b:a', '24k',
            '-application', 'voip',
            target_path,
        ]
        try:
            completed = subprocess.run(
                command,
                capture_output=True,
                timeout=60,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise VoiceNoteError('No se pudo convertir el audio a OGG Opus.') from exc
        if completed.returncode != 0 or not os.path.exists(target_path):
            raise VoiceNoteError('No se pudo convertir el audio a OGG Opus.')
        with open(target_path, 'rb') as handle:
            ogg = handle.read()
    finally:
        for path in (source_path, target_path):
            try:
                os.remove(path)
            except OSError:
                pass
    probe = tempfile.SpooledTemporaryFile()
    probe.write(ogg)
    probe.seek(0)
    info = inspect_ogg_opus(probe)
    probe.close()
    if not info or info.get('channels') != 1 or info.get('sample_rate') != 16000:
        raise VoiceNoteError('La nota de voz no quedó en OGG Opus mono a 16 kHz.')
    return ogg
