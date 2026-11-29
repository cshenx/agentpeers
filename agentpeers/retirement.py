"""Optional local retirement registry. It can refuse a route, never redirect it."""

import json
import os
from pathlib import Path
import stat
import uuid

from .addressing import is_session_id, validate_destination


def route_key(address):
    if is_session_id(address):
        runtime, identifier = address.split(":", 1)
        return runtime + ":" + str(uuid.UUID(identifier))
    return address


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Invalid retirement settings: duplicate JSON keys; no message submitted.")
        result[key] = value
    return result


def read_registry(path, *, private, optional=False):
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError as error:
        if optional:
            return []
        raise ValueError("The configured retired roster is missing; no message submitted.") from error
    except OSError as error:
        raise ValueError("Cannot safely read the retirement registry; no message submitted.") from error

    try:
        with os.fdopen(descriptor, "rb") as source:
            metadata = os.fstat(source.fileno())
            forbidden_mode = 0o077 if private else 0o022
            if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid()
                    or metadata.st_mode & forbidden_mode):
                raise ValueError("Retirement settings must be an owned regular file with safe permissions.")
            contents = source.read(16_385)
    except OSError as error:
        raise ValueError("Cannot safely read the retirement registry; no message submitted.") from error
    if len(contents) > 16_384:
        raise ValueError("Retirement settings exceed 16 KiB.")

    try:
        return json.loads(contents, object_pairs_hook=_unique_object)
    except (UnicodeError, json.JSONDecodeError, RecursionError) as error:
        raise ValueError("Invalid retirement settings; no message submitted.") from error


def retired_routes(root):
    data = read_registry(root / "retired-routes.json", private=True, optional=True)
    if isinstance(data, dict) and set(data) == {"roster_file"}:
        source = data["roster_file"]
        if not isinstance(source, str) or "\0" in source:
            raise ValueError("roster_file must be an absolute local path.")
        path = Path(source)
        if not path.is_absolute() or ".." in path.parts:
            raise ValueError("roster_file must be an absolute local path without '..'.")
        data = read_registry(path, private=False)
    if not isinstance(data, list):
        raise ValueError("The retirement registry must contain a list of routes.")
    result = {}
    for row in data:
        if not isinstance(row, dict) or set(row) != {"retired", "replacement"}:
            raise ValueError("Each retired route requires exactly retired and replacement.")
        old, replacement = row["retired"], row["replacement"]
        for address in (old,) if replacement is None else (old, replacement):
            validate_destination(address)
            if any(ord(character) < 32 or ord(character) == 127 for character in address):
                raise ValueError("Retirement registry addresses must fit on one line.")
        key = route_key(old)
        if key in result or key == route_key(replacement):
            raise ValueError("A retired route must be unique and name a different replacement.")
        result[key] = replacement
    if any(replacement is not None and route_key(replacement) in result for replacement in result.values()):
        raise ValueError("A replacement cannot itself be a retired route.")
    return result


def refusal(address, replacement):
    next_step = f"Send to {replacement!r}." if replacement else "No replacement is listed."
    return f"Destination {address!r} is retired. {next_step} No message was submitted or forwarded."


def require_active(address, retired, *, addressed_as=None):
    key = route_key(address)
    if key in retired:
        raise ValueError(refusal(addressed_as or address, retired[key]))
