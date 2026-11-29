"""Write an inbox response completely before its caller records wake evidence."""
import errno
import io
import sys


def write_stdout_line(line):
    stream = sys.stdout
    text = line + "\n"
    if isinstance(stream, io.TextIOWrapper) and isinstance(stream.buffer, io.FileIO):
        # An unbuffered TextIOWrapper can report success even when its raw
        # stream accepts only part of a write. Check every byte on that path.
        pending = memoryview(text.encode(stream.encoding, stream.errors))
        stream.flush()
        while pending:
            count = stream.buffer.write(pending)
            if not count:
                raise BlockingIOError(errno.EAGAIN, "inbox stdout would block")
            pending = pending[count:]
        return
    if stream.write(text) != len(text):
        raise OSError("incomplete inbox stdout write")
    stream.flush()
